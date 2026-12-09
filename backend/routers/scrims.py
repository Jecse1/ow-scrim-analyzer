# -*- coding: utf-8 -*-
"""routers/scrims.py — 세션·매치 등록/업로드/삭제/rebuild/상세 라우터(리팩토링 2단계 분리).

main.py 의 @app 엔드포인트를 APIRouter 로 이동(경로·메서드·함수명·데코레이터 인자 무변경,
@app.->@router. 만 변경). load_data/save_data/_delete_* 파일 I/O 헬퍼와 _json_lock 동반.
services/routers → main import 금지. DB 가용성 가드는 자체 판정.
"""
import os
import json
import glob
import uuid
import hashlib
import asyncio
import weakref
import tempfile
import threading
from datetime import datetime
from fastapi import APIRouter, HTTPException, Request, UploadFile, File, Form
from fastapi.concurrency import run_in_threadpool
from pydantic import ValidationError

_DB_IMPORT_ERROR = None
try:
    from sqlalchemy import select
    from db.database import AsyncSessionLocal
    from db import database as _database  # rebuild 백업 경로(_DB_PATH = SCRIM_DB_PATH 반영)
    from db.models import Session as DBSession, Match as DBMatch, Pause as DBPause, Round as DBRound, PlayerStat as DBPlayerStat, Event as DBEvent
    _DB_AVAILABLE = True
except Exception as _e:
    _DB_AVAILABLE = False
    _DB_IMPORT_ERROR = f'{type(_e).__name__}: {_e}'

from config import DATA_FILE, ROW_DATA_DIR, NUMERIC_FIELDS, BASE_TEAM, ROUND_TRANSITION_DRIFT_SEC
from session_ids import (require_session_id, is_valid_session_id, is_valid_hour, list_log_files,
                         list_log_part_files, log_part_name)
import config as _config  # DISCORD_WEBHOOK_URL 은 호출 시점에 읽는다(테스트에서 교체 가능)
from schemas import ScrimManualInput, BatchDeleteRequest, WinnerOverrideInput, SessionPatchInput, MatchPatchInput
from cache import _invalidate_response_cache
from serializers import _db_match_to_dict, _db_session_to_dict
from parsers.log_parser import parse_overwatch_log, parse_log_timestamp, time_str_to_seconds, resolve_map_type
from parsers.log_merge import merge_restart_logs, MergeError, summary_for_db, peek_map_mode
from parsers.log_precheck import precheck_log_text, precheck_summary
from services.winner_source import derive_winner_source
from services.abilities import extract_abilities, store_match_abilities, forget_match_abilities, start_backfill
from services.stats import calculate_pure_stats
from services.fight_analysis import compute_fights
from services.summary import summarize_session, format_session_message
from services.discord_webhook import schedule_webhook
from services import rebuild_job
from services.rebuild_job import raise_if_rebuilding as _raise_if_rebuilding
from schemas_summary import SessionCompleteResponse
from schemas_roster import RosterResponse
from log_time import tprint

_json_lock = threading.Lock()
router = APIRouter()


# DEPRECATED (Phase 5): scrim_data.json is no longer the source of truth. Kept for recovery only.
def load_data():
    if not os.path.exists(DATA_FILE):
        return []
    try:
        with open(DATA_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except:
        return []


# DEPRECATED (Phase 5): No longer called in normal operation.
def save_data(data):
    dir_name = os.path.dirname(os.path.abspath(DATA_FILE))
    fd, tmp_path = tempfile.mkstemp(dir=dir_name, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=4)
        os.replace(tmp_path, DATA_FILE)
    except Exception:
        try: os.unlink(tmp_path)
        except Exception: pass
        raise


# 가정: 세션 파일 = {id}_meta.json + {id}_{n}.txt(정확 일치) — 형제 세션 {id}_k 의 파일은 건드리지 않는다.
def _delete_scrim_files(scrim_id: str) -> list[str]:
    """scrim_id 관련 파일 전부 삭제, 실패한 파일 경로 반환"""
    warnings = []
    # 로그는 '{id}_{n}.txt' 정확 일치만(glob 접두 일치는 형제 세션 '{id}_1' 의 로그까지 지운다)
    patterns = [
        f"{ROW_DATA_DIR}/{scrim_id}_meta.json",
        *(path for _, path in list_log_files(ROW_DATA_DIR, scrim_id)),
        *(path for _, _, path in list_log_part_files(ROW_DATA_DIR, scrim_id)),   # 재시작 병합 원본
    ]
    for path in patterns:
        if os.path.exists(path):
            try:
                os.remove(path)
                tprint(f"[DELETE] 파일 삭제: {path}")
            except Exception as e:
                tprint(f"[DELETE] 파일 삭제 실패: {path}: {e}")
                warnings.append(f"파일 삭제 실패 ({os.path.basename(path)})")
    return warnings


def _delete_match_file(scrim_id: str, match_index: int) -> list[str]:
    """매치 로그 파일(+ 재시작 병합 원본) 삭제, 실패 시 warning 반환"""
    warnings = []
    paths = [f"{ROW_DATA_DIR}/{scrim_id}_{match_index}.txt",
             *(path for _, _, path in list_log_part_files(ROW_DATA_DIR, scrim_id, match_index))]
    for path in paths:
        if os.path.exists(path):
            try:
                os.remove(path)
                tprint(f"[DELETE] 파일 삭제: {path}")
            except Exception as e:
                tprint(f"[DELETE] 파일 삭제 실패: {path}: {e}")
                warnings.append(f"파일 삭제 실패 ({os.path.basename(path)})")
    return warnings


# 순번 변경 실패 응답(detail). 화면이 이 값으로 안내 문구를 고른다(ScrimDetail).
RENUMBER_FAILED = "log renumber failed"                    # 아무것도 바꾸지 않음
RENUMBER_ROLLBACK_FAILED = "log renumber rollback failed"  # DB·meta 는 그대로, 일부 파일이 옮겨진 채 남음(서버 로그에 위치)


class _RenumberError(Exception):
    def __init__(self, detail: str):
        super().__init__(detail)
        self.detail = detail


def _undo_file_moves(done: list) -> list:
    """옮긴 파일을 거꾸로 되돌린다. 되돌릴 자리에 이미 파일이 있거나 이동이 실패하면 그 파일은 그대로 두고
    (지우거나 덮지 않는다) 남은 위치를 서버 로그에 적는다. 반환: 되돌리지 못한 [(현재 경로, 원래 경로)]."""
    stuck = []
    for src, dst in reversed(done):
        try:
            if os.path.exists(src):
                raise FileExistsError(src)
            os.replace(dst, src)
        except OSError as e:
            stuck.append((dst, src))
            tprint(f"[PATCH] 로그 파일 되돌리기 실패 — 그대로 둠: {dst} (원래 {src}): {type(e).__name__}")
    return stuck


def _renumber_match_files(scrim_id: str, moves: list) -> list:
    """매치 순번 변경 시 원문 로그(+ 병합 원본) 파일 번호도 옮긴다. moves = [(옛 번호, 새 번호)].
    rebuild 는 파일 이름의 번호로 meta 매치를 찾으므로, 옮기지 않으면 교환된 두 매치가 서로의 로그를 파싱한다.
    교환(1↔2)이 서로 덮어쓰지 않게 전부 임시 이름으로 옮긴 뒤 새 이름으로 옮긴다. 이미 있는 파일은 덮지 않는다.
    DB 커밋 전에 부른다. 반환 = 실제로 한 이동 [(원래, 옮긴 곳)] — 커밋이 실패하면 _undo_file_moves 로 되돌린다.
    중간에 실패하면 한 이동을 되돌리고 _RenumberError(되돌리기까지 실패하면 RENUMBER_ROLLBACK_FAILED)."""
    stage1, stage2 = [], []
    for old, new in moves:
        srcs = [(f"{ROW_DATA_DIR}/{scrim_id}_{old}.txt", f"{ROW_DATA_DIR}/{scrim_id}_{new}.txt")]
        srcs += [(path, f"{ROW_DATA_DIR}/{log_part_name(scrim_id, new, part)}")
                 for _, part, path in list_log_part_files(ROW_DATA_DIR, scrim_id, old)]
        for src, dst in srcs:
            if os.path.exists(src):
                tmp = f"{src}.renumber"
                stage1.append((src, tmp))
                stage2.append((tmp, dst))
    done = []
    try:
        for src, dst in stage1 + stage2:
            if os.path.exists(dst):
                raise FileExistsError(dst)
            os.replace(src, dst)
            done.append((src, dst))
        return done
    except OSError as e:
        tprint(f"[PATCH] 로그 파일 번호 변경 실패 — 되돌림: {scrim_id} {moves}: {type(e).__name__}: {e}")
        stuck = _undo_file_moves(done)
        raise _RenumberError(RENUMBER_ROLLBACK_FAILED if stuck else RENUMBER_FAILED)


# 가정: meta.json 쓰기는 _json_lock + 임시 파일 교체로 원자적(단일 프로세스). meta 가 없으면 False.
def _update_meta_json(scrim_id: str, mutate) -> bool:
    """meta.json(rebuild 소스)을 잠금 하에 읽어 mutate(meta)->bool 적용 후 원자적으로 저장.
    mutate가 False를 반환하면 저장하지 않는다. 파일 없으면 False."""
    meta_path = f"{ROW_DATA_DIR}/{scrim_id}_meta.json"
    if not os.path.exists(meta_path):
        return False
    with _json_lock:
        with open(meta_path, "r", encoding="utf-8") as f:
            meta = json.load(f)
        if not mutate(meta):
            return False
        dir_name = os.path.dirname(os.path.abspath(meta_path))
        fd, tmp_path = tempfile.mkstemp(dir=dir_name, suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(meta, f, ensure_ascii=False, indent=4)
            os.replace(tmp_path, meta_path)
        except Exception:
            try: os.unlink(tmp_path)
            except Exception: pass
            raise
    return True


def _meta_sync(scrim_id: str, label: str, fn, *args) -> bool:
    """DB 커밋 뒤의 meta.json(rebuild 소스) 갱신을 감싼다. meta 가 없거나 쓰기 예외면 로그를 남기고 False —
    호출자는 응답에 meta_warning 을 붙인다(DB 는 이미 커밋됨). '바꿀 것 없음'(fn 이 False)은 실패가 아니다."""
    if not os.path.exists(f"{ROW_DATA_DIR}/{scrim_id}_meta.json"):
        tprint(f"[DB] {label} meta sync failed: {scrim_id}: meta.json 없음")
        return False
    try:
        fn(*args)
        return True
    except Exception as e:
        tprint(f"[DB] {label} meta sync failed: {scrim_id}: {e}")
        return False


def _remove_matches_from_meta(scrim_id: str, match_ids) -> bool:
    """meta.json(rebuild 소스)에서 삭제한 매치 항목을 뺀다. rebuild 는 meta 의 매치를 전부 다시 넣고
    deleted_at 을 복원하지 않으므로, 남겨 두면 삭제한 매치가 되살아난다(가정: 매치 삭제 = DB 소프트 삭제 + meta 제거)."""
    ids = set(match_ids)

    def mutate(meta):
        before = len(meta.get("matches", []))
        meta["matches"] = [m for m in meta.get("matches", []) if m.get("id") not in ids]
        return len(meta["matches"]) != before
    return _update_meta_json(scrim_id, mutate)


def _update_match_fields_in_meta(scrim_id: str, match_id: str, fields: dict) -> bool:
    """meta.json의 해당 매치에 fields를 병합(rebuild 복원 정합용)."""
    def mutate(meta):
        for m in meta.get("matches", []):
            if m.get("id") == match_id:
                m.update(fields)
                return True
        return False
    return _update_meta_json(scrim_id, mutate)


def _renumber_merge_files_in_meta(scrim_id: str, match_id: str, match_index: int) -> bool:
    """순번 변경 뒤 meta 병합 기록의 원본 파일 이름도 새 번호로(_renumber_match_files 와 짝).
    rebuild 는 기록된 이름이 log_part_name(id, 번호, k) 와 같아야 원본으로 다시 병합한다."""
    def mutate(meta):
        for m in meta.get("matches", []):
            rec = m.get("log_merge")
            if m.get("id") == match_id and isinstance(rec, dict) and rec.get("files"):
                rec["files"] = [log_part_name(scrim_id, match_index, k) for k in range(1, len(rec["files"]) + 1)]
                return True
        return False
    return _update_meta_json(scrim_id, mutate)


def _update_match_wo_in_meta(scrim_id: str, match_id: str, wo_value, winner_source=None) -> bool:
    """meta.json(rebuild 소스)의 해당 매치 winner_override 를 동기화한다.
    등록 경로(register_scrim_manual)와 동일 필드명·표현("" = 미보정)을 쓴다 —
    rebuild 복원 코드(_wo_snapshot.get(id) or m.get("winner_override") or None)와 정합.
    파일/매치가 없으면 False."""
    meta_path = f"{ROW_DATA_DIR}/{scrim_id}_meta.json"
    if not os.path.exists(meta_path):
        return False
    with _json_lock:
        with open(meta_path, "r", encoding="utf-8") as f:
            meta = json.load(f)
        changed = False
        for m in meta.get("matches", []):
            if m.get("id") == match_id:
                m["winner_override"] = wo_value or ""
                m["winner_source"] = winner_source
                changed = True
                break
        if not changed:
            return False
        dir_name = os.path.dirname(os.path.abspath(meta_path))
        fd, tmp_path = tempfile.mkstemp(dir=dir_name, suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(meta, f, ensure_ascii=False, indent=4)
            os.replace(tmp_path, meta_path)
        except Exception:
            try: os.unlink(tmp_path)
            except Exception: pass
            raise
    return True


# ── 팀명 치환·자리 바꾸기 공용 헬퍼(세션 편집·매치 편집·rebuild 공유) ──────────────
def _rename_team_in_result(result: str, old: str, new: str) -> str:
    """result 문자열의 팀명 치환 — 승자 이름이 정확히 old 일 때만("{팀} 승 (…)" 머리 또는 전체 일치).
    부분 문자열 치환은 다른 팀 이름(old='Z' → 'Zeta 승')까지 바꿔, rebuild 가 다시 만드는 result 와 어긋났다."""
    if not result:
        return result
    if result == old:
        return new
    if result.startswith(f"{old} 승 "):
        return new + result[len(old):]
    return result


# 가정: 팀명은 값으로만 식별(슬롯 무관) — 한 매치의 두 팀 이름은 서로 다르다.
async def _rename_team_in_match_db(db, match, old: str, new: str):
    """한 매치 범위에서 '팀명 문자열' 컬럼을 old→new 로 값 치환(DB만, meta는 호출자 담당).
    슬롯 순서와 무관한 값 기반 치환이라 자리 바꾸기 상태에서도 안전하다.
    대상: matches.team1_name/team2_name/winner/winner_override/result(부분문자열),
          rounds.winner, player_stats.team_name,
          events.player_team/target_team/winner/attacker/capturing_team/team.
    슬롯 숫자쌍(score_t1/t2 등)은 이름이 아니므로 건드리지 않는다."""
    from sqlalchemy import update as sa_update
    if match.team1_name == old: match.team1_name = new
    if match.team2_name == old: match.team2_name = new
    if (match.winner or "") == old: match.winner = new
    if (match.winner_override or "") == old: match.winner_override = new
    if match.result: match.result = _rename_team_in_result(match.result, old, new)
    await db.execute(sa_update(DBRound)
                     .where(DBRound.match_id == match.id, DBRound.winner == old)
                     .values(winner=new))
    await db.execute(sa_update(DBPlayerStat)
                     .where(DBPlayerStat.match_id == match.id, DBPlayerStat.team_name == old)
                     .values(team_name=new))
    for col in (DBEvent.player_team, DBEvent.target_team, DBEvent.winner,
                DBEvent.capturing_team, DBEvent.team, DBEvent.attacker):
        await db.execute(sa_update(DBEvent)
                         .where(DBEvent.match_id == match.id, col == old)
                         .values(**{col.key: new}))


# 가정: DB 는 화면 슬롯 순서, meta 는 로그 원본 순서 + teams_swapped 플래그.
async def _swap_team_slots_db(db, match):
    """1팀↔2팀 슬롯 교환(DB만). 이름 슬롯·슬롯 숫자쌍만 맞바꾸고 '이름값' 컬럼은 불변.
    교환: matches.team1_name↔team2_name, score_t1↔score_t2, total_final_blows_t1↔t2,
          rounds.final_blows_t1↔t2, events.score_t1↔score_t2.
    불변: player_stats.team_name, events.player_team/winner/attacker 등(선수의 소속 팀명은 자리와 무관).
    SQL 한 문장 내 a=b,b=a 는 원본값 기준으로 평가되어 정상 교환된다(SQLite/표준 SQL)."""
    from sqlalchemy import update as sa_update
    # result 원문 문자열의 선두 "(score_t1 : score_t2" 점수부도 슬롯과 함께 교환한다.
    # (로그 매치·winner_override 없음 경로는 serializer가 이 DB result 원문을 그대로 쓰므로 필요.
    #  승자명·타이브레이크 주석은 승/패 기준이라 교환하지 않고 보존.) 교환 전 점수로 치환.
    if match.result:
        _old = f"({match.score_t1 or 0} : {match.score_t2 or 0}"
        _new = f"({match.score_t2 or 0} : {match.score_t1 or 0}"
        if _old != _new and _old in match.result:
            match.result = match.result.replace(_old, _new, 1)
    match.team1_name, match.team2_name = match.team2_name, match.team1_name
    match.score_t1, match.score_t2 = match.score_t2, match.score_t1
    match.total_final_blows_t1, match.total_final_blows_t2 = (
        match.total_final_blows_t2, match.total_final_blows_t1)
    await db.execute(sa_update(DBRound).where(DBRound.match_id == match.id)
                     .values(final_blows_t1=DBRound.final_blows_t2,
                             final_blows_t2=DBRound.final_blows_t1))
    await db.execute(sa_update(DBEvent).where(DBEvent.match_id == match.id)
                     .values(score_t1=DBEvent.score_t2, score_t2=DBEvent.score_t1))


# 가정: 임시 토큰(\0swap\0)은 실제 팀명과 충돌하지 않는다.
async def _exchange_team_names_in_match_db(db, match, a: str, b: str):
    """한 매치에서 팀명 문자열 a↔b 를 '동시에' 맞교환(DB만, meta는 호출자 담당).
    슬롯 순서·슬롯 숫자쌍(score_t1/2 등)은 불변 — 값 기반 치환이므로 자리와 무관.
    등록 시 1팀·2팀명을 반대로 입력한 실수 교정용(자리 바꾸기 ↔ 와 다름: 슬롯·점수 보존,
    선수 소속·승자 등 '이름값'만 교환되어 집계의 our_side 기준이 뒤집힌다).
    구현: 임시 토큰을 거쳐 a→tmp, b→a, tmp→b 로 _rename_team_in_match_db 를 3회 재사용.
    tmp 는 실제 팀명과 충돌하지 않는 널 센티넬."""
    if a == b:
        return
    tmp = "\u0000swap\u0000"
    await _rename_team_in_match_db(db, match, a, tmp)
    await _rename_team_in_match_db(db, match, b, a)
    await _rename_team_in_match_db(db, match, tmp, b)


def _rename_team_in_meta_match(scrim_id: str, match_id: str, old: str, new: str) -> bool:
    """meta.json의 해당 매치에서 팀명 값 old→new 치환(값 기반, 슬롯 무관).
    meta는 로그 원본 순서(natural)를 유지하므로 old 값이 어느 슬롯에 있든 잡힌다."""
    def mutate(meta):
        changed = False
        for m in meta.get("matches", []):
            if m.get("id") != match_id:
                continue
            for k in ("team1_name", "team2_name", "team_1_name", "team_2_name",
                      "winner", "winner_override"):
                if m.get(k) == old:
                    m[k] = new; changed = True
            if m.get("result") and _rename_team_in_result(m["result"], old, new) != m["result"]:
                m["result"] = _rename_team_in_result(m["result"], old, new); changed = True
            # 로그 매치 meta는 rounds를 저장하지 않지만(rebuild가 재생성), 있으면 winner 동일 규칙 적용.
            for rnd in m.get("rounds", []):
                if rnd.get("winner") == old:
                    rnd["winner"] = new; changed = True
        return changed
    return _update_meta_json(scrim_id, mutate)


def _exchange_team_names_in_meta_match(scrim_id: str, match_id: str, a: str, b: str) -> bool:
    """meta.json의 해당 매치에서 팀명 a↔b 동시 교환(값 기반, 슬롯 무관).
    DB 쪽 _exchange_team_names_in_match_db 와 동일한 임시 토큰 3단 치환으로
    _rename_team_in_meta_match 를 재사용. 교환은 메타 팀명 값 자체를 바꾸므로
    rebuild 는 별도 플래그 없이 재파싱(custom_t1/t2 = 메타 값)만으로 복원된다."""
    if a == b:
        return False
    tmp = "\u0000swap\u0000"
    r1 = _rename_team_in_meta_match(scrim_id, match_id, a, tmp)
    r2 = _rename_team_in_meta_match(scrim_id, match_id, b, a)
    r3 = _rename_team_in_meta_match(scrim_id, match_id, tmp, b)
    return r1 or r2 or r3


def _meta_teams_swapped(scrim_id: str, match_id: str) -> bool:
    """meta.json 에서 그 매치의 teams_swapped(자리 바꾸기) 플래그. meta 가 없거나 읽을 수 없으면 False."""
    try:
        with open(f"{ROW_DATA_DIR}/{scrim_id}_meta.json", "r", encoding="utf-8") as f:
            meta = json.load(f)
    except (OSError, ValueError):
        return False
    return any(m.get("id") == match_id and bool(m.get("teams_swapped")) for m in meta.get("matches", []))


def _toggle_swap_in_meta_match(scrim_id: str, match_id: str) -> bool:
    """meta.json의 해당 매치 teams_swapped 플래그 토글. meta 팀명은 로그 원본 순서로 두고
    이 플래그로만 표시 방향을 기록한다 — rebuild가 재파싱(원본 순서) 후 _swap_team_slots_db 재적용."""
    def mutate(meta):
        for m in meta.get("matches", []):
            if m.get("id") == match_id:
                m["teams_swapped"] = not bool(m.get("teams_swapped", False))
                return True
        return False
    return _update_meta_json(scrim_id, mutate)


# rebuild 진행 상태는 services/rebuild_job(plans 쓰기와 공용). 재구축은 운영 DB 사본 위에서 돌아 그동안 운영 DB 에
# 쓴 것은 교체 때 사라지므로, 진행 중이면 쓰기 API·중복 rebuild 는 409.


# 등록 직렬화: "ID 고르기 → DB 커밋 → meta 확정" 사이에 다른 등록이 끼면 같은 ID 를 골라 PK 충돌(500)이나
# 삭제 ID 재사용 시 두 세션의 매치가 한 ID 에 섞였다. 프로세스(=이벤트 루프)당 잠금 1개 — 운영은 uvicorn 단일 워커.
# 루프별로 따로 두는 것은 테스트에서 TestClient 마다 루프가 달라서다(asyncio.Lock 은 처음 기다린 루프에 묶인다).
_REGISTER_LOCKS: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()


def _register_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _REGISTER_LOCKS.get(loop)
    if lock is None:
        lock = _REGISTER_LOCKS[loop] = asyncio.Lock()
    return lock


# 가정: ID = YYMMDD+시작시+종료시(+_n). 등록은 프로세스 내 잠금으로 직렬화, meta 는 DB 커밋 뒤 확정.
@router.post("/api/scrim/manual-register")
async def register_scrim_manual(request: Request):
    _raise_if_rebuilding()
    async with _register_lock():
        return await _register_scrim_manual_locked(request)


async def _register_scrim_manual_locked(request: Request):
    if not _DB_AVAILABLE:
        raise HTTPException(status_code=503, detail="Database not available")
    try:
        raw_body = await request.json()
        data = ScrimManualInput(**raw_body)
    except Exception as e:
        print(f"❌ [DEBUG] Validation Error: {e}")
        if isinstance(e, ValidationError):
            fields = sorted({".".join(str(x) for x in err.get("loc", ())) for err in e.errors()})
            raise HTTPException(status_code=422, detail=f"Validation Error: {', '.join(fields)}")
        raise HTTPException(status_code=422, detail="Validation Error: invalid request body")
    # 시각은 세션 ID(=파일명)에 그대로 들어간다 — 두 자리 00~23 만
    if not (is_valid_hour(data.start_time) and is_valid_hour(data.end_time)):
        raise HTTPException(status_code=422, detail="startHour/endHour must be 00-23")

    try:
        dt = datetime.strptime(data.date, "%Y-%m-%d")
        base_id = f"{dt.strftime('%y%m%d')}{data.start_time.zfill(2)}{data.end_time.zfill(2)}"
    except:
        base_id = datetime.now().strftime("%y%m%d%H%M")

    # 세션 ID 중복 확인은 DB(삭제 행 포함) 기준. 살아 있는 세션의 ID 는 _1, _2 … 접미사로 피하고,
    # 삭제된 세션의 ID 는 그대로 재사용한다(아래 DB 저장에서 삭제 표시를 푼다). 세션을 지우면
    # meta.json 도 지워지므로 파일 유무만 보면 삭제된 행과 ID 가 겹쳐 새 매치가 목록에서 빠진다.
    # DB 행 없이 meta.json 만 남은 ID 는 덮어쓰지 않도록 피한다.
    new_scrim_id = base_id
    counter = 0
    async with AsyncSessionLocal() as db:
        while True:
            row = await db.get(DBSession, new_scrim_id)
            if row is not None and row.deleted_at is not None:
                break
            if row is None and not os.path.exists(f"{ROW_DATA_DIR}/{new_scrim_id}_meta.json"):
                break
            counter += 1
            new_scrim_id = f"{base_id}_{counter}"
    require_session_id(new_scrim_id)

    processed_matches = []
    
    for idx, match in enumerate(data.matches):
        video_offset = time_str_to_seconds(match.start_time)
        processed_pauses = []
        if match.pauses and len(match.pauses) > 0:
            for p in match.pauses:
                s_sec = time_str_to_seconds(p.start)
                e_sec = time_str_to_seconds(p.end)
                
                if s_sec > 0 and e_sec > 0 and s_sec != e_sec:
                    if s_sec > e_sec:
                        s_sec, e_sec = e_sec, s_sec
                    
                    processed_pauses.append({
                        "start_sec": s_sec,
                        "end_sec": e_sec,
                        "duration": e_sec - s_sec
                    })
        
        processed_pauses.sort(key=lambda x: x["start_sec"])

        # 승패 보정: 실제 팀명일 때만 인정(그 외 값은 무시 → 미보정)
        # 팀명/맵명 앞뒤 공백 제거 — 앞뒤 공백이 섞이면(예: ' TeamA' vs 'TeamA') 기준팀 필터·팀 목록이 갈라짐
        t1_name = (match.team1Name or "").strip() or "1팀"
        t2_name = (match.team2Name or "").strip() or "2팀"
        wo = (match.winner_override or "").strip()
        if wo not in (t1_name, t2_name):
            wo = ""

        # 수기(로그 없는) 매치: source='manual' + winner/score 직접 저장(원본=사용자 입력).
        src = "manual" if (match.source or "log") == "manual" else "log"
        manual_winner = ""
        if src == "manual":
            # 'Draw' = 무승부(로그 매치 winner_override 표기와 동일). 미정('')이고 스코어가
            # 입력돼 있으면 자동 판정(큰 쪽 승, 동점 = Draw; 0:0은 미입력으로 보고 미정 유지).
            mw = (match.winner or "").strip()
            s1 = int(match.score_t1 or 0)
            s2 = int(match.score_t2 or 0)
            if mw in (t1_name, t2_name, "Draw"):
                manual_winner = mw
            elif s1 != s2:
                manual_winner = t1_name if s1 > s2 else t2_name
            elif s1 > 0:
                manual_winner = "Draw"

        processed_matches.append({
            "id": str(uuid.uuid4()),
            "match_index": idx + 1,
            "map_name": (match.map_name or "").strip(),
            "team1_name": t1_name,
            "team2_name": t2_name,
            "result": match.result,
            "winner_override": wo,
            "source": src,
            "winner": manual_winner,
            "score_t1": int(match.score_t1 or 0) if src == "manual" else 0,
            "score_t2": int(match.score_t2 or 0) if src == "manual" else 0,
            "video_url": match.video_url or "",
            "video_offset": video_offset,
            "video_start_sec": match.video_start_sec if src == "manual" else None,
            "video_end_sec": match.video_end_sec if src == "manual" else None,
            "pauses": processed_pauses,
            "timeline": {"duration_sec": 0},
            "rounds": [], "stats": [],
            "fights": [], "fight_metrics": {}
        })
        processed_matches[-1]["winner_source"] = derive_winner_source(processed_matches[-1])

    new_scrim = {
        "id": new_scrim_id,
        "scrim_name": data.scrim_name,
        "date": data.date,
        "start_time": data.start_time,
        "end_time": data.end_time,
        "matches": processed_matches
    }
    # 세션 종류·출처(대회 결과)는 값이 있을 때만 meta 에 남긴다 — 스크림 meta 는 예전과 같은 모양. rebuild 가 복원.
    if data.kind:
        new_scrim["kind"] = data.kind
    if data.source_url:
        new_scrim["source_url"] = data.source_url

    # meta.json 은 DB 커밋이 성공한 뒤에만 확정한다 — 먼저 임시 파일에 쓰고 커밋 후 os.replace.
    # (예전: meta 를 먼저 써서 DB 실패·PK 충돌 시 고아 meta 가 남거나 다른 요청의 meta 를 덮었다)
    meta_path = f"{ROW_DATA_DIR}/{new_scrim_id}_meta.json"
    fd, meta_tmp = tempfile.mkstemp(dir=os.path.dirname(os.path.abspath(meta_path)), suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(new_scrim, f, ensure_ascii=False, indent=4)

    try:
        async with AsyncSessionLocal() as db:
            existing = await db.get(DBSession, new_scrim_id)
            if not existing:
                db.add(DBSession(
                    id=new_scrim_id,
                    scrim_name=data.scrim_name,
                    date=data.date,
                    start_time=data.start_time,
                    end_time=data.end_time,
                    kind=data.kind,
                    source_url=data.source_url,
                ))
            elif existing.deleted_at is not None:
                # 삭제된 세션의 ID 재사용: 삭제 표시를 풀고 새 입력값으로 갱신. 이전 매치는 삭제 상태 그대로 둔다.
                existing.deleted_at = None
                existing.updated_at = datetime.utcnow()
                existing.scrim_name = data.scrim_name
                existing.date = data.date
                existing.start_time = data.start_time
                existing.end_time = data.end_time
                existing.kind = data.kind
                existing.source_url = data.source_url
                tprint(f"[DB] register: 삭제된 세션 ID 재사용 {new_scrim_id}")
            for m in processed_matches:
                db.add(DBMatch(
                    id=m["id"],
                    session_id=new_scrim_id,
                    match_index=m["match_index"],
                    map_name=m["map_name"],
                    team1_name=m["team1_name"],
                    team2_name=m["team2_name"],
                    result=m["result"],
                    winner_override=m.get("winner_override") or None,
                    source=m.get("source") or "log",
                    winner=m.get("winner") or "",
                    winner_source=m.get("winner_source"),
                    score_t1=m.get("score_t1") or 0,
                    score_t2=m.get("score_t2") or 0,
                    video_url=m["video_url"],
                    video_offset=m["video_offset"],
                    video_start_sec=m.get("video_start_sec"),
                    video_end_sec=m.get("video_end_sec"),
                ))
                for p in m["pauses"]:
                    db.add(DBPause(
                        match_id=m["id"],
                        start_sec=p["start_sec"],
                        end_sec=p["end_sec"],
                        duration=p["duration"],
                    ))
            await db.commit()
            tprint(f"[DB] register OK: {new_scrim_id}")
    except Exception as e:
        tprint(f"[DB] register_scrim_manual failed: {e}")
        try: os.unlink(meta_tmp)
        except OSError: pass
        raise HTTPException(status_code=500, detail="DB write failed")

    _invalidate_response_cache()
    resp = {"status": "success", "scrim_id": new_scrim_id}
    try:
        os.replace(meta_tmp, meta_path)
    except OSError as e:   # DB 는 커밋됨 — 응답·로그로 알린다(rebuild 소스 누락)
        tprint(f"[DB] register meta sync failed: {new_scrim_id}: {e}")
        resp["meta_warning"] = "meta_sync_failed"
    return resp


async def _raise_if_session_deleted(scrim_id: str):
    """세션이 삭제 상태면 409. 삭제된 세션 아래에 쓰거나 완료 처리하면 목록에 보이지 않으므로 오류로 알린다."""
    async with AsyncSessionLocal() as db:
        sess = await db.get(DBSession, scrim_id)
    if sess is not None and sess.deleted_at is not None:
        raise HTTPException(status_code=409, detail=f"Session {scrim_id} is deleted")


def _decode_log_bytes(content: bytes):
    """업로드 로그 바이트 → (텍스트, cp949 대체 여부). UTF-8 실패 시 cp949(errors=ignore)."""
    try:
        return content.decode("utf-8"), False
    except:
        return content.decode("cp949", errors="ignore"), True


def _merge_logs(texts_names: list) -> tuple:
    """재시작으로 갈린 로그 [(텍스트, 원본 파일 이름)] → (병합 텍스트, info). 병합 불가면 MergeError.
    전환 보정 초는 영상 링크가 쓰는 값과 같게(맵 → resolve_map_type → ROUND_TRANSITION_DRIFT_SEC, 맵을 모르면 로그 모드)."""
    mp, mode = peek_map_mode(texts_names[0][0])
    drift = ROUND_TRANSITION_DRIFT_SEC.get(resolve_map_type(mp or ""), ROUND_TRANSITION_DRIFT_SEC.get(mode or "", 0))
    return merge_restart_logs(texts_names, drift_sec=drift)


def _merge_http_error(e: MergeError) -> HTTPException:
    """병합 불가 → 422. detail = {code, params} (프론트가 code 로 문구를 고른다)."""
    return HTTPException(status_code=422, detail=e.to_detail())


async def _read_upload_logs(file: UploadFile, file2) -> tuple:
    """업로드 파일 1~2개 → (파서에 넘길 텍스트, cp949 대체 여부, 병합 info|None, 원본 바이트 [정렬 순서]).
    2개면 파일 시각 순으로 정렬·병합(스레드풀). 병합 불가는 422 — 디스크·DB 를 건드리기 전에 끝난다."""
    content = await file.read()
    text, enc_fallback = _decode_log_bytes(content)
    if file2 is None:
        return text, enc_fallback, None, []
    content2 = await file2.read()
    text2, enc2 = _decode_log_bytes(content2)
    try:
        merged, info = await run_in_threadpool(
            _merge_logs, [(text, file.filename or ""), (text2, file2.filename or "")])
    except MergeError as e:
        raise _merge_http_error(e)
    raw_by_sha = {hashlib.sha256(t.encode("utf-8")).hexdigest(): raw for t, raw in ((text, content), (text2, content2))}
    raws = [raw_by_sha[p["sha256"]] for p in info["parts"]]
    return merged, enc_fallback or enc2, info, raws


# 가정: 매치는 등록으로 이미 존재. 원문 로그·DB 는 커밋 성공 시에만 함께 바뀌고, 교환 매치는 원본 순서로 파싱.
@router.post("/api/matches/upload")
async def upload_match_log(scrim_id: str = Form(...), match_index: int = Form(...), file: UploadFile = File(...),
                           dry_run: str = Form(None), adopt: str = Form(None), file2: UploadFile = File(None)):
    """로그 업로드/교체. dry_run='1' 이면 파싱만 하고 저장 없이 수기값과의 차이(diff)를 돌려준다.
    file2: 재시작으로 갈린 같은 맵의 다른 로그(선택). 있으면 두 로그를 한 매치 로그로 이어 붙여(parsers/log_merge) 파싱하고,
      원본 2개({id}_{n}.part1/2.txt)와 병합본({id}_{n}.txt)을 함께 보관한다. 병합 불가 = 422 {code, params}.
    adopt: 수기(source='manual') 매치에 로그를 붙일 때 차이 처리 방식 —
      'parsed'(기본) = 맵·승자·스코어 전부 파싱값 채택,
      'keep'   = 맵은 수기값 유지, 파싱 winner/score는 컬럼에 저장하고 수기 winner를 winner_override로 이동(원본 보존 규칙과 일관)."""
    _raise_if_rebuilding()
    if not _DB_AVAILABLE:
        raise HTTPException(status_code=503, detail="Database not available")
    require_session_id(scrim_id)
    await _raise_if_session_deleted(scrim_id)  # 원문 파일을 쓰기 전에 거른다
    # 매치 존재 확인도 파일 쓰기 전에 — 없는(삭제된) 매치에 원문 파일이 남지 않게
    async with AsyncSessionLocal() as db:
        _exists = (await db.execute(
            select(DBMatch.id)
            .where(DBMatch.session_id == scrim_id, DBMatch.match_index == match_index, DBMatch.deleted_at.is_(None))
        )).first()
    if _exists is None:
        raise HTTPException(status_code=404, detail="Match not found")

    log_text, enc_fallback, merge_info, part_raws = await _read_upload_logs(file, file2)

    is_dry = (dry_run or "").strip() in ("1", "true", "yes")
    # 원문 로그는 DB 커밋이 성공한 뒤에만 교체한다 — 먼저 같은 폴더 임시 파일에 쓰고 커밋 후 os.replace.
    # (예전: 파싱·DB 전에 덮어써 실패 시 디스크는 새 로그·DB 는 옛 결과 → 다음 rebuild 가 새 로그를 재파싱)
    log_path = f"{ROW_DATA_DIR}/{scrim_id}_{match_index}.txt"
    log_tmp = None
    part_tmps = []   # [(임시 파일, 최종 경로)] — 병합 원본(업로드 바이트 그대로)
    if not is_dry:
        fd, log_tmp = tempfile.mkstemp(dir=os.path.dirname(os.path.abspath(log_path)), suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(log_text)
        for k, raw in enumerate(part_raws, start=1):
            fd, tmp = tempfile.mkstemp(dir=os.path.dirname(os.path.abspath(log_path)), suffix=".tmp")
            with os.fdopen(fd, "wb") as f:
                f.write(raw)
            part_tmps.append((tmp, f"{ROW_DATA_DIR}/{log_part_name(scrim_id, match_index, k)}"))
    merge_summary = summary_for_db(merge_info) if merge_info else None

    try:
        from sqlalchemy.orm import selectinload as _sil
        from sqlalchemy import delete as sa_delete
        async with AsyncSessionLocal() as db:
            result = await db.execute(
                select(DBMatch)
                .where(DBMatch.session_id == scrim_id, DBMatch.match_index == match_index, DBMatch.deleted_at.is_(None))
                .options(_sil(DBMatch.pauses))
            )
            db_match = result.scalars().first()
            if not db_match:
                raise HTTPException(status_code=404, detail="Match not found")

            match_id_val = db_match.id
            # 자리 바꾸기(teams_swapped) 매치: rebuild 는 로그 원본 순서 팀명으로 파싱한 뒤 _swap_team_slots_db 를
            # 다시 적용한다. 업로드도 같은 경로 — 교환된 현재 슬롯명으로 파싱하면 선수 소속·점수가 rebuild 와 달라졌다.
            swapped = _meta_teams_swapped(scrim_id, match_id_val)
            c_t1 = db_match.team2_name if swapped else db_match.team1_name   # 로그 원본 순서
            c_t2 = db_match.team1_name if swapped else db_match.team2_name

            # 사전 검사·파싱·계산(DB 쓰기 전 구간)은 CPU 작업 — 스레드풀에서 돌려 이벤트 루프를 막지 않는다.
            pre, parsed, target_match, game_setup_sec = await run_in_threadpool(
                _parse_upload_log, log_text, enc_fallback, c_t1, c_t2, scrim_id, match_index, is_dry)
            # 선수 기록이 하나도 없으면(빈 파일·로그 아님) 거부 — 받으면 기존 매치 결과·원문 로그를 0:0 로 덮는다(명단 API 와 같은 기준)
            if not any((parsed.get("rounds_stats") or {}).values()):
                raise HTTPException(status_code=422, detail="선수 기록(player_stat)이 없습니다 — 오버워치 워크숍 로그 파일인지 확인하세요")
            pre_resp = {"warnings": pre["warnings"], "warning_count": pre["warning_count"]}
            # 로그로 승자를 못 가린 무승부면 사유(판정 경로)를 응답에 싣는다(경고 표시용 — 저장·판정 무관).
            _wpath = (target_match.get("winner_detail") or {}).get("path") or ""
            if target_match.get("winner") == "Draw" and _wpath.startswith("undetermined"):
                pre_resp["undetermined_reason"] = _wpath

            # 수기 매치에 로그를 붙일 때: 수기값 vs 파싱값 차이(맵·승자·스코어)
            prev_source = db_match.source or "log"
            parsed_map = (parsed.get("map_name") or "").strip()
            diff = {}
            if prev_source == "manual":
                if parsed_map and parsed_map != (db_match.map_name or ""):
                    diff["map_name"] = {"manual": db_match.map_name or "", "parsed": parsed_map}
                if (target_match.get("winner") or "") != (db_match.winner or ""):
                    diff["winner"] = {"manual": db_match.winner or "", "parsed": target_match.get("winner") or ""}
                # 비교는 화면(현재 슬롯) 기준 — 자리 바꾸기 매치는 파싱 점수(원본 순서)를 뒤집어 맞춘다
                p1, p2 = target_match.get("score_t1", 0), target_match.get("score_t2", 0)
                if swapped:
                    p1, p2 = p2, p1
                if (p1, p2) != (db_match.score_t1 or 0, db_match.score_t2 or 0):
                    diff["score"] = {"manual": f"{db_match.score_t1 or 0}:{db_match.score_t2 or 0}",
                                     "parsed": f"{p1}:{p2}"}
            if merge_summary:
                pre_resp["merge"] = merge_summary
            if is_dry:
                # 파싱만 — DB·파일 무변경. 프론트가 diff를 보여주고 adopt를 정해 재호출한다.
                return {"status": "dry_run", "source": prev_source, "diff": diff, **pre_resp}
            ability = await extract_abilities(log_text, parsed)  # 스킬 사용 줄(별도 저장소) — 저장은 커밋 뒤

            if prev_source == "manual" and (adopt or "parsed") == "keep":
                # 수기값 유지: 맵은 수기값 그대로, 수기 winner는 winner_override로 이동(파싱 원본은 winner 컬럼에)
                manual_winner = (db_match.winner or "").strip()
                if manual_winner and manual_winner != (target_match.get("winner") or ""):
                    db_match.winner_override = manual_winner
            elif prev_source == "manual" and parsed_map:
                db_match.map_name = parsed_map  # 파싱값 채택
            db_match.source = "log"
            if swapped:   # 원본 순서로 되돌린 뒤 파싱값을 넣고, 라운드·이벤트까지 넣은 다음 슬롯을 다시 교환한다
                db_match.team1_name, db_match.team2_name = c_t1, c_t2

            db_match.winner = target_match.get("winner", "")
            db_match.score_t1 = target_match.get("score_t1", 0)
            db_match.score_t2 = target_match.get("score_t2", 0)
            db_match.result = target_match.get("result", "")
            db_match.duration_sec = target_match.get("timeline", {}).get("duration_sec", 0)
            db_match.total_final_blows_t1 = target_match.get("total_final_blows_t1", 0)
            db_match.total_final_blows_t2 = target_match.get("total_final_blows_t2", 0)
            db_match.winner_detail = json.dumps(target_match.get("winner_detail"), ensure_ascii=False) if target_match.get("winner_detail") else None
            db_match.winner_source = derive_winner_source(db_match)

            db_match.game_setup_sec = game_setup_sec  # _parse_upload_log 에서 추출
            db_match.log_merge = json.dumps(merge_summary, ensure_ascii=False) if merge_summary else None

            await db.execute(sa_delete(DBEvent).where(DBEvent.match_id == match_id_val))
            await db.execute(sa_delete(DBPlayerStat).where(DBPlayerStat.match_id == match_id_val))
            await db.execute(sa_delete(DBRound).where(DBRound.match_id == match_id_val))

            for rnd in target_match.get("rounds", []):
                db_round = DBRound(
                    match_id=match_id_val,
                    round_number=rnd.get("round_number", 0),
                    winner=rnd.get("winner", ""),
                    duration_sec=rnd.get("duration_sec", 0),
                    final_blows_t1=rnd.get("final_blows_t1", 0),
                    final_blows_t2=rnd.get("final_blows_t2", 0),
                    # 로그 교체 = 새 라운드 구성 → VOD 보정은 자동(NULL)으로 초기화
                    video_delta_sec=rnd.get("video_delta_sec"),
                )
                db.add(db_round)
                await db.flush()
                for stat in rnd.get("stats", []):
                    db.add(DBPlayerStat(
                        round_id=db_round.id,
                        match_id=match_id_val,
                        team_name=stat.get("team_name", ""),
                        player_name=stat.get("player_name", ""),
                        hero_name=stat.get("hero_name", ""),
                        hero_image=stat.get("hero_image", ""),
                        slot_index=stat.get("slot_index", -1),
                        **{f: stat.get(f, 0) for f in NUMERIC_FIELDS},
                    ))
                for ev in rnd.get("events", []):
                    et = ev.get("event_type", "")
                    db.add(DBEvent(
                        round_id=db_round.id,
                        match_id=match_id_val,
                        event_type=et,
                        timestamp=float(ev.get("timestamp", 0)),
                        game_timestamp=float(ev.get("game_timestamp", 0)) if ev.get("game_timestamp") is not None else None,
                        player_name=ev.get("player_name"),
                        player_team=ev.get("player_team"),
                        player_hero=ev.get("player_hero"),
                        player_hero_img=ev.get("player_hero_img"),
                        ability=ev.get("ability"),
                        target_name=ev.get("target_name"),
                        target_team=ev.get("target_team"),
                        target_hero=ev.get("target_hero"),
                        target_hero_img=ev.get("target_hero_img"),
                        round_number=int(ev["round_number"]) if ev.get("round_number") is not None else None,
                        winner=ev.get("winner"),
                        attacker=ev.get("attacker"),
                        description=ev.get("desc"),
                        score_t1=int(ev["score_t1"]) if ev.get("score_t1") is not None else None,
                        score_t2=int(ev["score_t2"]) if ev.get("score_t2") is not None else None,
                        capturing_team=ev.get("capturing_team"),
                        new_index=int(ev["new_index"]) if ev.get("new_index") is not None else None,
                        old_index=int(ev["old_index"]) if ev.get("old_index") is not None else None,
                        team=ev.get("team"),
                    ))
            if swapped:
                await db.flush()   # 방금 넣은 rounds/events 가 UPDATE 대상이 되도록
                await _swap_team_slots_db(db, db_match)
            await db.commit()
            tprint(f"[DB] upload OK: match={match_id_val}")
            log_ok = True
            try:
                os.replace(log_tmp, log_path)
                log_tmp = None
                new_parts = set()
                while part_tmps:
                    tmp, dst = part_tmps[0]
                    os.replace(tmp, dst)
                    part_tmps.pop(0)
                    new_parts.add(dst)
                # 이전 업로드의 병합 원본 중 이번에 쓰지 않은 것(병합 → 단일 교체 등)은 지운다
                for _i, _k, old in list_log_part_files(ROW_DATA_DIR, scrim_id, match_index):
                    if old not in new_parts:
                        os.remove(old)
            except OSError as e:   # DB 는 커밋됨 — 원문(rebuild 소스)만 옛 것. 500 대신 경고(임시 파일은 finally 가 지움)
                tprint(f"[DB] upload log sync failed: {scrim_id} #{match_index}: {e}")
                log_ok = False
            await store_match_abilities(match_id_val, ability)  # 로그 교체면 그 매치 스킬 행을 통째로 바꾼다
            _invalidate_response_cache()  # 커밋 직후(아래 meta 쓰기가 실패해도 캐시가 DB 보다 낡지 않게)
            # meta.json 동기화(rebuild 소스): source 전환·(채택 결과) 맵·winner_override
            meta_ok = _meta_sync(scrim_id, "upload", _update_match_fields_in_meta, scrim_id, match_id_val, {
                "source": "log",
                "map_name": db_match.map_name,
                "winner_override": db_match.winner_override or "",
                "winner_source": db_match.winner_source,
                "winner_detail": target_match.get("winner_detail"),
                "precheck": {"warning_count": pre["warning_count"],
                             "codes": sorted(pre["counts"]["by_code"])},
                # 재시작 병합 기록(rebuild 가 원본으로 다시 병합). 단일 로그 업로드면 지운다(None).
                "log_merge": {**merge_info, "files": [log_part_name(scrim_id, match_index, k)
                                                      for k in range(1, len(merge_info["parts"]) + 1)]}
                             if merge_info else None,
            })
            resp = {"status": "success", "diff": diff, **pre_resp}
            if not meta_ok:
                resp["meta_warning"] = "meta_sync_failed"
            if not log_ok:
                resp["log_warning"] = "log_sync_failed"
            return resp
    except HTTPException:
        raise
    except Exception as e:
        tprint(f"[DB] upload_match_log failed: {e}")
        raise HTTPException(status_code=500, detail="DB error")
    finally:
        for tmp in [log_tmp, *(t for t, _d in part_tmps)]:   # 커밋 전에 끝남(404·파싱·DB 오류) — 기존 원문 로그는 그대로
            if tmp:
                try: os.unlink(tmp)
                except OSError: pass


def _parse_upload_log(log_text: str, enc_fallback: bool, c_t1: str, c_t2: str,
                      scrim_id: str, match_index: int, is_dry: bool):
    """upload_match_log 의 파싱·계산 구간(동기, 스레드풀 실행). DB·파일 접근 없음.
    반환: (사전 검사 결과, parse_overwatch_log 결과, calculate_pure_stats 로 채운 매치 dict, game_setup_sec)."""
    # 사전 검사(경고 수집 전용 — 거부하지 않음). 파서가 조용히 버릴 줄을 응답·meta·서버 로그에 남긴다.
    pre = precheck_log_text(log_text, encoding_fallback=enc_fallback)
    tprint(f"[PRECHECK] {scrim_id} #{match_index}{' (dry_run)' if is_dry else ''}: {precheck_summary(pre)}")

    parsed = parse_overwatch_log(log_text, custom_t1=c_t1, custom_t2=c_t2)
    target_match: dict = {}
    calculate_pure_stats(parsed, target_match, match_label=f"{scrim_id} #{match_index}")

    # 신규 방식: setup_complete의 real_timestamp 추출 → game_setup_sec 저장
    # -2 보정 없이 real_ts 그대로 저장. events.timestamp는 이미 (real_ts - 2)이므로
    # 빼면 자연스럽게 2초 전 점프 효과 발생 (사용자 의도 유지)
    game_setup_sec = None
    for _line in log_text.splitlines():
        if ",setup_complete," in _line:
            _real_ts = parse_log_timestamp(_line.strip())
            game_setup_sec = max(0, _real_ts)
            break
    return pre, parsed, target_match, game_setup_sec


# 명단 추출용 임시 팀명. 로그 필드는 ',' 로 나뉘므로 ',' 를 포함한 값은 어떤 원시 팀 라벨·선수명과도 같을 수 없다.
_ROSTER_PLACEHOLDER = {1: "__roster,team1__", 2: "__roster,team2__"}


def _first_match_start_labels(log_text: str):
    """파서(log_parser.py:97-108)와 같은 규칙으로 첫 match_start 의 원시 팀 라벨 2개를 읽는다(없으면 1팀/2팀)."""
    t1, t2 = "1팀", "2팀"
    for line in log_text.splitlines():
        if ",match_start," in line:
            parts = line.strip().split(',')
            try:
                base_idx = parts.index("match_start")
                t1 = parts[base_idx + 4].strip()
                t2 = parts[base_idx + 5].strip()
            except: pass
            break
    return t1, t2


# exclude_unset: merge 는 병합했을 때만 싣는다(로그 1개 응답은 예전과 같은 모양). 경고 dict 는 키를 모두 채워 보내므로 영향 없음.
@router.post("/api/logs/roster", response_model=RosterResponse, response_model_exclude_unset=True)
async def extract_log_roster(file: UploadFile = File(...), file2: UploadFile = File(None)):
    """등록 전 로그 1개의 팀별 선수·영웅 명단(등록 모달 "우리 팀" 선택용). DB·파일 쓰기 없음.
    file2(재시작으로 갈린 같은 맵의 다른 로그)가 있으면 업로드와 같이 병합한 로그의 명단 + merge 요약.
    병합 불가는 422 {code, params} — 첨부 단계에서 등록을 막는 데 쓴다.

    파서는 upload 와 같은 인자(custom_t1/custom_t2)로 호출하되 팀명은 임시값을 넘기고,
    응답 label 은 원시 라벨로 되돌린다. slot 1 = 첫 match_start 의 첫 팀 = 등록 시 team1_name 자리.
    선수 기록이 하나도 없으면(빈 파일·로그 아님) 422.
    """
    if file2 is not None:
        log_text, enc_fallback, info, _raws = await _read_upload_logs(file, file2)
        res = await run_in_threadpool(_extract_roster_from_text, log_text, enc_fallback)
        return {**res, "merge": summary_for_db(info)}
    content = await file.read()
    # 디코딩·사전 검사·파싱·명단 조립은 CPU 작업 — 스레드풀에서 돌려 이벤트 루프(다른 요청)를 막지 않는다.
    return await run_in_threadpool(_extract_roster_from_bytes, content)


def _extract_roster_from_bytes(content: bytes) -> dict:
    """extract_log_roster 본문(동기). HTTPException 은 그대로 호출자에게 전달된다."""
    return _extract_roster_from_text(*_decode_log_bytes(content))


def _extract_roster_from_text(log_text: str, enc_fallback: bool) -> dict:
    pre = precheck_log_text(log_text, encoding_fallback=enc_fallback)
    warnings = list(pre["warnings"])
    warning_count = pre["warning_count"]

    try:
        parsed = parse_overwatch_log(log_text, custom_t1=_ROSTER_PLACEHOLDER[1], custom_t2=_ROSTER_PLACEHOLDER[2])
    except Exception as e:
        raise HTTPException(status_code=422, detail=f"로그 파싱 실패({type(e).__name__})")

    slot_of = {v: k for k, v in _ROSTER_PLACEHOLDER.items()}
    # (slot, 선수) → {"slot_index", "heroes": {영웅: 최대 플레이 시간}}
    players = {1: {}, 2: {}}
    extra_labels = set()
    for stats in (parsed.get("rounds_stats") or {}).values():
        for (team, name, hero), st in stats.items():
            slot = slot_of.get(team)
            if slot is None:
                extra_labels.add(team)
                continue
            p = players[slot].setdefault(name, {"slot_index": st.get("slot_index", 99), "heroes": {}})
            p["slot_index"] = min(p["slot_index"], st.get("slot_index", 99))
            t = st.get("hero_time_played") or 0
            if t >= p["heroes"].get(hero, -1):
                p["heroes"][hero] = t

    if not players[1] and not players[2]:
        raise HTTPException(status_code=422, detail="선수 기록(player_stat)이 없습니다 — 오버워치 워크숍 로그 파일인지 확인하세요")

    for label in sorted(extra_labels):
        warning_count += 1
        warnings.append({"code": "roster_extra_team", "line": None, "event": "player_stat",
                         "message": f"첫 match_start 의 두 팀 외 팀 라벨 — 명단에서 제외 ({label})"})

    # 영웅 = 경기 누적 플레이 시간 > 0 만(시간 내림차순 → 영웅명). player_stat 은 라운드 준비 시간(게임 시계 정지)에
    # 거쳐 간 영웅도 0초로 내보내므로 그런 대기실 픽은 뺀다. 0초뿐인 선수는 명단에 남기고 heroes 만 비운다(팀 식별용).
    def _ingame_heroes(heroes):
        return [h for h, t in sorted(heroes.items(), key=lambda hv: (-hv[1], hv[0])) if t > 0]

    labels = _first_match_start_labels(log_text)
    teams = []
    for slot in (1, 2):
        rows = sorted(players[slot].items(), key=lambda kv: (kv[1]["slot_index"], kv[0]))
        teams.append({
            "slot": slot,
            "label": labels[slot - 1],
            "players": [{"name": n, "heroes": _ingame_heroes(p["heroes"])} for n, p in rows],
        })
    return {"teams": teams, "warnings": warnings, "warning_count": warning_count}


@router.get("/api/admin/db-status")
async def db_status():
    if not _DB_AVAILABLE:
        tprint(f"[DB] db_status: import failed: {_DB_IMPORT_ERROR}")
        return {"db_available": False, "error": "DB modules not available"}
    try:
        from sqlalchemy import func as sa_func
        async with AsyncSessionLocal() as db:
            db_sessions  = (await db.execute(select(sa_func.count()).select_from(DBSession).where(DBSession.deleted_at.is_(None)))).scalar()
            db_sess_del  = (await db.execute(select(sa_func.count()).select_from(DBSession).where(DBSession.deleted_at.isnot(None)))).scalar()
            db_matches   = (await db.execute(select(sa_func.count()).select_from(DBMatch).where(DBMatch.deleted_at.is_(None)))).scalar()
            db_match_del = (await db.execute(select(sa_func.count()).select_from(DBMatch).where(DBMatch.deleted_at.isnot(None)))).scalar()
            db_rounds    = (await db.execute(select(sa_func.count()).select_from(DBRound))).scalar()
            db_ps        = (await db.execute(select(sa_func.count()).select_from(DBPlayerStat))).scalar()
            db_events    = (await db.execute(select(sa_func.count()).select_from(DBEvent))).scalar()

        return {
            "db_available": True,
            "db": {
                "sessions": db_sessions, "sessions_deleted": db_sess_del,
                "matches": db_matches, "matches_deleted": db_match_del,
                "rounds": db_rounds, "player_stats": db_ps, "events": db_events,
            },
            "soft_deleted": {"sessions": db_sess_del, "matches": db_match_del},
            "legacy_json_backup_exists": os.path.exists("scrim_data.json.phase5_backup"),
        }
    except Exception as e:
        tprint(f"[DB] db_status failed: {e}")
        return {"db_available": True, "error": "DB query failed"}


# 가정: meta.json + 원문 로그가 정본(삭제 매치는 meta 에 없음). 진행 중 쓰기는 409, winner_override 는 DB 스냅샷 우선.
# 202 즉시 응답 + 백그라운드 작업 — 결과는 GET /api/admin/rebuild-db/status (예전: 끝까지 붙잡아 nginx 60초 504).
@router.post("/api/admin/rebuild-db", status_code=202)
async def rebuild_database():
    if not _DB_AVAILABLE:
        raise HTTPException(status_code=503, detail="Database not available")
    _raise_if_rebuilding()   # 중복 실행 409
    shortfall = _rebuild_disk_shortfall(_database._DB_PATH)
    if shortfall:
        tprint(f"[REBUILD] 디스크 여유 부족 — 시작 안 함: {shortfall}")
        rebuild_job.record_rejected("Insufficient disk space", shortfall)
        raise HTTPException(status_code=507, detail="Insufficient disk space")
    return rebuild_job.start(_rebuild_database_locked)


@router.get("/api/admin/rebuild-db/status")
async def rebuild_database_status():
    """{state: idle|running|done|failed, job_id, started_at, finished_at, phase, sessions, matches, rounds, events,
    parse_errors, backup_created(파일명), error(고정 문구), reason(디스크 부족 사유)}. 마지막 결과는 다음 실행까지 유지."""
    return rebuild_job.status()


_REBUILD_DISK_MARGIN = 64 * 1024 * 1024   # 임시 파일(DB 1개분) + 여유. 기준 = DB 크기×2 + 64MB


def _rebuild_disk_shortfall(db_path: str) -> "str | None":
    """디스크 여유가 DB×2+64MB 미만이면 사유 문자열, 충분하면 None."""
    import shutil as _shutil
    size = os.path.getsize(db_path) if os.path.exists(db_path) else 0
    need = size * 2 + _REBUILD_DISK_MARGIN
    free = _shutil.disk_usage(os.path.dirname(db_path) or ".").free
    if free < need:
        return f"free {free // (1024 * 1024)}MB < need {need // (1024 * 1024)}MB (db {size // (1024 * 1024)}MB x2 + 64MB)"
    return None


def _snapshot_db(src: str, dst: str) -> None:
    """운영 DB 의 일관된 사본(sqlite backup API — 페이지 단위라 스키마·rebuild 대상 밖 테이블까지 그대로)."""
    import sqlite3
    s, d = sqlite3.connect(src), sqlite3.connect(dst)
    try:
        s.backup(d)
    finally:
        d.close()
        s.close()


def _remove_rebuild_tmp(tmp_path: str) -> None:
    for p in (tmp_path, tmp_path + "-journal"):
        try:
            if os.path.exists(p):
                os.remove(p)
        except OSError as e:
            tprint(f"[REBUILD] tmp remove failed: {os.path.basename(p)}: {type(e).__name__}")


async def _rebuild_database_locked(job_id: "str | None" = None, set_phase=lambda phase: None):
    """운영 DB 사본(임시 파일) 위에서 재구축한 뒤 원자 교체한다. 그동안 운영 DB 는 읽기 그대로 서비스되고
    (쓰기는 rebuild 상태로 409), 실패하면 임시 파일만 지운다 — 운영 DB·엔진 무변경."""
    from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import NullPool

    if not _DB_AVAILABLE:
        raise HTTPException(status_code=503, detail="Database not available")

    # 엔진이 쓰는 DB 파일 그대로(SCRIM_DB_PATH 반영). 예전 "data/scrim.db" 는 작업 폴더 기준이라 경로 재지정을 무시했다.
    db_path = _database._DB_PATH
    backup_path = f"{db_path}.before_rebuild_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
    tmp_path = _database.rebuild_tmp_path(db_path, job_id or uuid.uuid4().hex)
    set_phase("copy")
    try:
        # 스레드풀 — 큰 DB 복사가 이벤트 루프를 막지 않게(그동안 들어온 쓰기는 rebuild 상태로 409)
        await run_in_threadpool(_snapshot_db, db_path, tmp_path)
        tprint(f"[REBUILD] 임시 사본: {os.path.basename(tmp_path)}")
    except Exception as e:
        tprint(f"[REBUILD] DB snapshot failed: {type(e).__name__}: {e}")
        _remove_rebuild_tmp(tmp_path)
        raise HTTPException(status_code=500, detail="Backup failed")

    tmp_engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}", poolclass=NullPool,
                                     connect_args={"check_same_thread": False})
    try:
        # 파싱은 스레드풀(순수 계산) — 예전엔 이벤트 루프에서 돌아 그동안 모든 요청이 멈췄다
        set_phase("parse")
        new_scrims, parse_errors = await run_in_threadpool(_parse_rebuild_sources)
        set_phase("build")
        totals = await _rebuild_into(sessionmaker(tmp_engine, class_=AsyncSession, expire_on_commit=False), new_scrims)
        await tmp_engine.dispose()
        set_phase("swap")
        backup_method = await _database.swap_db_file(AsyncSessionLocal, db_path, tmp_path, backup_path)
        tprint(f"[REBUILD] 교체 완료(백업 {backup_method}): {os.path.basename(backup_path)}")
    except Exception as e:
        tprint(f"[REBUILD] rebuild_database failed: {type(e).__name__}: {e}")
        await tmp_engine.dispose()
        _remove_rebuild_tmp(tmp_path)
        raise HTTPException(status_code=500, detail="DB rebuild failed")

    merge_rewritten = _apply_merge_rewrites(new_scrims)   # DB 교체가 끝난 뒤에만 원문 쪽을 바꾼다
    start_backfill(force=True)  # 스킬 저장소도 재파싱한 매치 단위로 교체(백그라운드, 응답을 기다리게 하지 않음)
    _invalidate_response_cache()
    return {
        "success": True,
        "backup_created": backup_path,
        **totals,
        "parse_errors": parse_errors,
        "merge_rewritten": merge_rewritten,
    }


def _parse_rebuild_sources():
    """meta.json·원문 로그 → (new_scrims, parse_errors). 순수 계산이라 스레드풀에서 돈다(내용은 예전 rebuild 본문 그대로)."""
    tprint("[REBUILD] raw 파일 파싱 시작...")
    meta_files = sorted(glob.glob(f"{ROW_DATA_DIR}/*_meta.json"), reverse=True)
    new_scrims: list = []
    parse_errors: list[str] = []

    for meta_path in meta_files:
        cur_file = meta_path  # parse_errors 에 남길 '어느 파일'
        try:
            with open(meta_path, "r", encoding="utf-8") as f:
                scrim_obj = json.load(f)
            scrim_id = scrim_obj["id"]
            if not is_valid_session_id(scrim_id):
                parse_errors.append(f"{os.path.basename(meta_path)}: invalid session id")
                tprint(f"[REBUILD] 건너뜀(형식 밖 세션 ID): {meta_path}")
                continue
            # '{id}_{n}.txt' 정확 일치만 — 접두 glob 은 형제 '{id}_1_2.txt' 를 int('1_2')=12 로 붙였다
            log_files = list_log_files(ROW_DATA_DIR, scrim_id)
            if not log_files:
                tprint(f"[REBUILD] 경고: {scrim_id} 로그 없음 (메타만 등록)")
            for match_index, log_path in log_files:
                cur_file = log_path
                with open(log_path, "r", encoding="utf-8") as lf:
                    log_text = lf.read()
                target_match = next((m for m in scrim_obj.get("matches", []) if m.get("match_index") == match_index), None)
                if target_match and target_match.get("log_merge"):
                    # 재시작 병합 매치: 원본으로 다시 병합(결과가 저장본과 다르면 교체 성공 뒤 병합본·meta 갱신)
                    log_text, new_rec, err = _rebuild_merged_text(scrim_id, match_index, target_match["log_merge"], log_text)
                    if err:
                        parse_errors.append(f"{os.path.basename(log_path)}: {err}")
                    if new_rec:
                        target_match["log_merge"] = new_rec
                        target_match["_merge_rewrite"] = log_text
                if target_match:
                    offset_save = target_match.get("video_offset", 0)
                    pauses_save = target_match.get("pauses", [])
                    c_t1 = target_match.get("team1_name", "1팀")
                    c_t2 = target_match.get("team2_name", "2팀")
                    parsed = parse_overwatch_log(log_text, custom_t1=c_t1, custom_t2=c_t2)
                    calculate_pure_stats(parsed, target_match, match_label=f"{scrim_id} #{match_index}")
                    target_match["video_offset"] = offset_save
                    target_match["pauses"] = pauses_save
                    # setup_complete real_timestamp 추출 (-2 보정 없이)
                    _gss = None
                    for _line in log_text.splitlines():
                        if ",setup_complete," in _line:
                            _real_ts = parse_log_timestamp(_line.strip())
                            _gss = max(0, _real_ts)
                            break
                    target_match["game_setup_sec"] = _gss
                    # 라운드별 VOD 보정 복원 — meta.json의 rounds_delta(수기 입력 스냅샷)를
                    # 재계산된 rounds에 round_number 기준으로 다시 얹는다.
                    _rd = {d.get("round_number"): d.get("video_delta_sec")
                           for d in (target_match.get("rounds_delta") or [])}
                    for _rnd in target_match.get("rounds", []):
                        if _rnd.get("round_number") in _rd:
                            _rnd["video_delta_sec"] = _rd[_rnd.get("round_number")]
            new_scrims.append(scrim_obj)
        except Exception as e:
            where = os.path.basename(cur_file)
            if isinstance(e, json.JSONDecodeError):
                where += f" line {e.lineno}"
            parse_errors.append(f"{where}: {type(e).__name__}")
            tprint(f"[REBUILD] 파싱 실패: {meta_path}: {e}")

    tprint(f"[REBUILD] 파싱 완료: {len(new_scrims)} scrims. DB 재구축 시작...")
    return new_scrims, parse_errors


def _rebuild_merged_text(scrim_id: str, match_index: int, rec: dict, stored_text: str):
    """meta log_merge 기록 → (파싱할 텍스트, 바뀐 기록|None, 오류 문구|None).
    원본 파일이 있고 sha 가 기록과 같으면 기록된 파일 이름·drift_sec 로 다시 병합한다(같은 입력 → 같은 결과).
    결과가 저장된 병합본과 같으면 바뀐 기록 None. 다르면(병합 규칙이 바뀐 경우) 새 결과와 새 기록.
    원본이 없거나 바뀌었으면 저장된 병합본 그대로(오류 문구로 알림)."""
    files = rec.get("files") or []
    parts = rec.get("parts") or []
    if not files or len(files) != len(parts):
        return stored_text, None, "merge record invalid"
    texts = []
    for k, (fname, p) in enumerate(zip(files, parts), start=1):
        if fname != log_part_name(scrim_id, match_index, k):   # meta 값을 경로에 쓰기 전 규칙 확인
            return stored_text, None, "merge record invalid"
        try:
            with open(f"{ROW_DATA_DIR}/{fname}", "rb") as f:
                text, _enc = _decode_log_bytes(f.read())
        except OSError:
            return stored_text, None, f"merge source missing ({fname})"
        if hashlib.sha256(text.encode("utf-8")).hexdigest() != p.get("sha256"):
            return stored_text, None, f"merge source changed ({fname})"
        texts.append((text, p.get("name") or ""))
    try:
        merged, info = merge_restart_logs(texts, drift_sec=rec.get("drift_sec", 0))
    except MergeError as e:
        return stored_text, None, f"merge failed ({e.code})"
    if merged == stored_text:
        return stored_text, None, None
    return merged, {**info, "files": files}, None


def _apply_merge_rewrites(new_scrims: list) -> list:
    """rebuild 교체 성공 뒤: 다시 병합한 결과가 저장본과 달랐던 매치의 병합본·meta 기록을 새 결과로 바꾼다. 반환 '{세션} #{n}' 목록."""
    done = []
    for scrim_obj in new_scrims:
        sid = scrim_obj["id"]
        for m in scrim_obj.get("matches", []):
            text = m.pop("_merge_rewrite", None)
            if text is None:
                continue
            idx = m.get("match_index")
            path = f"{ROW_DATA_DIR}/{sid}_{idx}.txt"
            try:
                fd, tmp = tempfile.mkstemp(dir=os.path.dirname(os.path.abspath(path)), suffix=".tmp")
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(text)
                os.replace(tmp, path)
                _meta_sync(sid, "rebuild merge", _update_match_fields_in_meta, sid, m.get("id"), {"log_merge": m["log_merge"]})
                done.append(f"{sid} #{idx}")
                tprint(f"[REBUILD] 병합본 갱신: {sid} #{idx}")
            except OSError as e:
                tprint(f"[REBUILD] 병합본 갱신 실패: {sid} #{idx}: {type(e).__name__}")
    return done


async def _rebuild_into(session_factory, new_scrims: list) -> dict:
    """session_factory 의 DB(임시 사본)를 new_scrims 로 다시 채운다 — 삭제·삽입·자리 바꾸기 재적용은 예전 본문 그대로."""
    from sqlalchemy import delete as sa_delete

    total_sessions = total_matches = total_rounds = total_events = 0
    # 예외는 호출자(_rebuild_database_locked)가 받아 임시 파일을 지운다
    async with session_factory() as db:
        # 수기 승패 보정(winner_override)은 DB에만 있으므로 재구축 전 스냅샷 → 재구축 후 복원
        # (video_offset/pauses가 meta.json에서 보존되는 것과 같은 원칙)
        _wo_rows = await db.execute(select(DBMatch.id, DBMatch.winner_override)
                                    .where(DBMatch.winner_override.isnot(None)))
        _wo_snapshot = {row[0]: row[1] for row in _wo_rows}
        await db.execute(sa_delete(DBEvent))
        await db.execute(sa_delete(DBPlayerStat))
        await db.execute(sa_delete(DBRound))
        await db.execute(sa_delete(DBPause))
        await db.execute(sa_delete(DBMatch))
        await db.execute(sa_delete(DBSession))
        await db.flush()

        swapped_matches = []   # teams_swapped=true 매치 — 삽입·flush 후 일괄 슬롯 교환
        for scrim_obj in new_scrims:
            scrim_id = scrim_obj["id"]
            db.add(DBSession(
                id=scrim_id,
                scrim_name=scrim_obj.get("scrim_name", ""),
                date=scrim_obj.get("date", ""),
                start_time=scrim_obj.get("start_time", ""),
                end_time=scrim_obj.get("end_time", ""),
                # 세션 종류·출처는 DB 에만 두면 재구축 때 스크림으로 되돌아간다 → meta 값 복원(없으면 NULL = 스크림)
                kind=scrim_obj.get("kind") or None,
                source_url=scrim_obj.get("source_url") or None,
            ))
            total_sessions += 1

            for m in scrim_obj.get("matches", []):
                match_id_val = m.get("id") or str(uuid.uuid4())
                dbm = DBMatch(
                    id=match_id_val,
                    session_id=scrim_id,
                    match_index=m.get("match_index", 0),
                    map_name=m.get("map_name", ""),
                    team1_name=m.get("team1_name") or m.get("team_1_name", ""),
                    team2_name=m.get("team2_name") or m.get("team_2_name", ""),
                    winner=m.get("winner", ""),
                    winner_override=_wo_snapshot.get(match_id_val) or m.get("winner_override") or None,
                    score_t1=m.get("score_t1", 0),
                    score_t2=m.get("score_t2", 0),
                    result=m.get("result", ""),
                    source=m.get("source") or "log",
                    video_url=m.get("video_url", ""),
                    video_offset=m.get("video_offset", 0),
                    video_start_sec=m.get("video_start_sec"),
                    video_end_sec=m.get("video_end_sec"),
                    game_setup_sec=m.get("game_setup_sec"),
                    log_merge=json.dumps(summary_for_db(m["log_merge"]), ensure_ascii=False) if m.get("log_merge") else None,
                    duration_sec=m.get("timeline", {}).get("duration_sec", 0),
                    total_final_blows_t1=m.get("total_final_blows_t1", 0),
                    total_final_blows_t2=m.get("total_final_blows_t2", 0),
                )
                # 승자 출처: 재파싱 결과(winner_detail)와 복원된 override 로 다시 파생(meta 의 옛 값은 쓰지 않음 —
                # 분류 규칙이 바뀌면 meta 값이 낡을 수 있다). 수기 매치는 winner_detail 없이 같은 규칙.
                _wd = m.get("winner_detail")
                dbm.winner_detail = json.dumps(_wd, ensure_ascii=False) if _wd else None
                dbm.winner_source = derive_winner_source(dbm)
                db.add(dbm)
                # 자리 바꾸기 복원: meta는 로그 원본 순서 → 재파싱으로 선수 소속이 정확히 복원된 뒤
                # 이 매치만 라이브와 동일한 _swap_team_slots_db 를 재적용(이름+슬롯 숫자쌍 교환).
                if m.get("teams_swapped"):
                    swapped_matches.append(dbm)
                for p in m.get("pauses", []):
                    db.add(DBPause(
                        match_id=match_id_val,
                        start_sec=p.get("start_sec", 0),
                        end_sec=p.get("end_sec", 0),
                        duration=p.get("duration", 0),
                    ))
                total_matches += 1
                await db.flush()

                for rnd in m.get("rounds", []):
                    db_round = DBRound(
                        match_id=match_id_val,
                        round_number=rnd.get("round_number", 0),
                        winner=rnd.get("winner", ""),
                        duration_sec=rnd.get("duration_sec", 0),
                        final_blows_t1=rnd.get("final_blows_t1", 0),
                        final_blows_t2=rnd.get("final_blows_t2", 0),
                        video_delta_sec=rnd.get("video_delta_sec"),
                    )
                    db.add(db_round)
                    await db.flush()
                    total_rounds += 1

                    for stat in rnd.get("stats", []):
                        db.add(DBPlayerStat(
                            round_id=db_round.id,
                            match_id=match_id_val,
                            team_name=stat.get("team_name", ""),
                            player_name=stat.get("player_name", ""),
                            hero_name=stat.get("hero_name", ""),
                            hero_image=stat.get("hero_image", ""),
                            slot_index=stat.get("slot_index", -1),
                            **{f: stat.get(f, 0) for f in NUMERIC_FIELDS},
                        ))
                    for ev in rnd.get("events", []):
                        et = ev.get("event_type", "")
                        db.add(DBEvent(
                            round_id=db_round.id,
                            match_id=match_id_val,
                            event_type=et,
                            timestamp=float(ev.get("timestamp", 0)),
                            game_timestamp=float(ev.get("game_timestamp", 0)) if ev.get("game_timestamp") is not None else None,
                            player_name=ev.get("player_name"),
                            player_team=ev.get("player_team"),
                            player_hero=ev.get("player_hero"),
                            player_hero_img=ev.get("player_hero_img"),
                            ability=ev.get("ability"),
                            target_name=ev.get("target_name"),
                            target_team=ev.get("target_team"),
                            target_hero=ev.get("target_hero"),
                            target_hero_img=ev.get("target_hero_img"),
                            round_number=int(ev["round_number"]) if ev.get("round_number") is not None else None,
                            winner=ev.get("winner"),
                            attacker=ev.get("attacker"),
                            description=ev.get("desc"),
                            score_t1=int(ev["score_t1"]) if ev.get("score_t1") is not None else None,
                            score_t2=int(ev["score_t2"]) if ev.get("score_t2") is not None else None,
                            capturing_team=ev.get("capturing_team"),
                            new_index=int(ev["new_index"]) if ev.get("new_index") is not None else None,
                            old_index=int(ev["old_index"]) if ev.get("old_index") is not None else None,
                            team=ev.get("team"),
                        ))
                        total_events += 1

        # 모든 삽입(이름·winner_override 복원 포함) 후 자리 바꾸기 매치만 슬롯 교환 재적용.
        # rounds/events UPDATE 가 방금 삽입분을 대상으로 동작하도록 먼저 flush.
        if swapped_matches:
            await db.flush()
            for dbm in swapped_matches:
                await _swap_team_slots_db(db, dbm)

        await db.commit()
        tprint(f"[REBUILD] 완료: sessions={total_sessions} matches={total_matches} rounds={total_rounds} events={total_events}")
    return {"sessions": total_sessions, "matches": total_matches, "rounds": total_rounds, "events": total_events}


@router.get("/api/scrims/{scrim_id}")
async def get_scrim_detail(scrim_id: str):
    if not _DB_AVAILABLE:
        raise HTTPException(status_code=503, detail="Database not available")
    try:
        from sqlalchemy.orm import selectinload
        async with AsyncSessionLocal() as db:
            result = await db.execute(
                select(DBSession)
                .where(DBSession.id == scrim_id, DBSession.deleted_at.is_(None))
                .options(selectinload(DBSession.matches).selectinload(DBMatch.pauses))
            )
            session = result.scalars().first()
            if not session:
                raise HTTPException(status_code=404, detail="Scrim not found")
            session.matches = [m for m in (session.matches or []) if m.deleted_at is None]
            return _db_session_to_dict(session)
    except HTTPException:
        raise
    except Exception as e:
        tprint(f"[DB] get_scrim_detail failed: {e}")
        raise HTTPException(status_code=500, detail="DB error")


# DEPRECATED (Phase 5): No longer used. Kept for manual recovery only.
def _find_session_in_json(scrim_id: str) -> dict | None:
    for scrim in load_data():
        if scrim.get("id") == scrim_id:
            return scrim
    return None


# DEPRECATED (Phase 5): No longer used. Kept for manual recovery only.
def _find_match_in_json(match_id: str) -> dict | None:
    for scrim in load_data():
        for m in scrim.get("matches", []):
            if m.get("id") == match_id:
                return m
    return None


@router.get("/api/matches/{match_id}")
async def get_match_detail(match_id: str):
    if not _DB_AVAILABLE:
        raise HTTPException(status_code=503, detail="Database not available")
    try:
        from sqlalchemy.orm import selectinload
        async with AsyncSessionLocal() as db:
            result = await db.execute(
                select(DBMatch)
                .where(DBMatch.id == match_id, DBMatch.deleted_at.is_(None))
                .options(
                    selectinload(DBMatch.rounds).selectinload(DBRound.player_stats),
                    selectinload(DBMatch.rounds).selectinload(DBRound.events),
                    selectinload(DBMatch.pauses),
                )
            )
            db_match = result.scalars().first()
            if not db_match:
                raise HTTPException(status_code=404, detail="Match not found")
            return _db_match_to_dict(db_match, full=True)
    except HTTPException:
        raise
    except Exception as e:
        tprint(f"[DB] get_match_detail failed: {e}")
        raise HTTPException(status_code=500, detail="DB error")


# ── 사후 승패 보정(winner_override) ─────────────────────────────
# 가정: 원본 winner 불변, override 는 1팀명·2팀명·Draw·null 만, meta 동기화(실패는 meta_warning).
@router.patch("/api/matches/{match_id}/winner-override")
async def update_match_winner_override(match_id: str, body: WinnerOverrideInput):
    """이미 등록된 매치의 수기 승패 보정을 갱신한다(무승부/미기록 매치 교정용).
    검증: 값은 해당 매치의 team1_name/team2_name 중 하나 또는 null(해제)만 허용.
    원본 winner 컬럼은 무변경 — winner_override 만 갱신하고 meta.json(rebuild 소스)도 동기화."""
    _raise_if_rebuilding()
    if not _DB_AVAILABLE:
        raise HTTPException(status_code=503, detail="Database not available")

    wo = (body.winner_override or "").strip() or None

    try:
        async with AsyncSessionLocal() as db:
            result = await db.execute(
                select(DBMatch).where(DBMatch.id == match_id, DBMatch.deleted_at.is_(None))
            )
            m = result.scalars().first()
            if not m:
                raise HTTPException(status_code=404, detail="Match not found")
            # "Draw" = 무승부로 수기 판정(오판정 승자를 무승부로 교정하는 용도)
            if wo is not None and wo not in (m.team1_name, m.team2_name, "Draw"):
                raise HTTPException(
                    status_code=422,
                    detail=f"winner_override must be one of ['{m.team1_name}', '{m.team2_name}', 'Draw'] or null",
                )
            m.winner_override = wo  # 원본 winner 무변경
            m.winner_source = derive_winner_source(m)  # 해제(null)면 원본 기준으로 재파생
            ws = m.winner_source
            scrim_id = m.session_id
            await db.commit()
            tprint(f"[DB] winner_override 갱신: match={match_id} → {wo!r}")
    except HTTPException:
        raise
    except Exception as e:
        tprint(f"[DB] update_match_winner_override failed: {e}")
        raise HTTPException(status_code=500, detail="DB error")

    _invalidate_response_cache()  # meta 쓰기보다 먼저(실패해도 캐시가 DB 보다 낡지 않게)
    resp = {"success": True, "match_id": match_id, "winner_override": wo or ""}
    if not _meta_sync(scrim_id, "winner_override", _update_match_wo_in_meta, scrim_id, match_id, wo, ws):
        resp["meta_warning"] = "meta_sync_failed"
    return resp


# ── 세션 정보 수정 ─────────────────────────────────────────────
# 가정: 기준 팀명은 세션 단위로 바꾸지 않는다. 삭제된 매치는 DB 치환 대상이 아니다.
@router.patch("/api/sessions/{scrim_id}")
async def patch_session(scrim_id: str, body: SessionPatchInput):
    """세션 이름·날짜·팀명 정정. 팀명은 등록 시 오타 교정 용도 —
    BASE_TEAM(기준 팀)은 변경 거부, 상대팀명만 치환 가능.
    치환 시 그 세션의 matches(team1/team2/winner/winner_override)·player_stats·events
    팀 컬럼을 한 트랜잭션에서 일괄 갱신하고 meta.json도 동기화한다."""
    _raise_if_rebuilding()
    if not _DB_AVAILABLE:
        raise HTTPException(status_code=503, detail="Database not available")

    rn_from = (body.team_rename_from or "").strip()
    rn_to = (body.team_rename_to or "").strip()
    if bool(rn_from) != bool(rn_to):
        raise HTTPException(status_code=422, detail="teamRenameFrom/teamRenameTo must be given together")
    if rn_from:
        if rn_from == BASE_TEAM:
            raise HTTPException(status_code=422, detail=f"기준 팀({BASE_TEAM})의 이름은 변경할 수 없습니다")
        if rn_to == BASE_TEAM:
            raise HTTPException(status_code=422, detail=f"상대팀명을 기준 팀({BASE_TEAM})으로 바꿀 수 없습니다")

    try:
        from sqlalchemy.orm import selectinload as _sil
        async with AsyncSessionLocal() as db:
            result = await db.execute(
                select(DBSession).where(DBSession.id == scrim_id, DBSession.deleted_at.is_(None))
                .options(_sil(DBSession.matches))
            )
            s = result.scalars().first()
            if not s:
                raise HTTPException(status_code=404, detail="Session not found")

            if body.scrim_name is not None:
                s.scrim_name = body.scrim_name.strip() or s.scrim_name
            if body.date is not None and body.date.strip():
                s.date = body.date.strip()

            renamed_match_ids = []
            if rn_from:
                # 세션 내 각 매치에 공용 치환 헬퍼 적용(매치 편집과 동일 로직 공유).
                # 값 기반이라 결과는 기존 일괄 UPDATE와 동일 — 회귀 검증 대상.
                # 한 매치의 두 팀이 같은 이름이 되면 선수 소속이 합쳐져 되돌릴 수 없다(매치 편집의 같은 이름 422 와 같은 규칙)
                for m in (s.matches or []):
                    if m.deleted_at is None and {m.team1_name, m.team2_name} == {rn_from, rn_to}:
                        raise HTTPException(status_code=422,
                                            detail=f"#{m.match_index} 매치의 1팀명과 2팀명이 같아집니다")
                for m in (s.matches or []):
                    if m.deleted_at is not None:
                        continue
                    before = (m.team1_name, m.team2_name, m.winner, m.winner_override, m.result)
                    await _rename_team_in_match_db(db, m, rn_from, rn_to)
                    if before != (m.team1_name, m.team2_name, m.winner, m.winner_override, m.result):
                        renamed_match_ids.append(m.id)
            await db.commit()
    except HTTPException:
        raise
    except Exception as e:
        tprint(f"[DB] patch_session failed: {e}")
        raise HTTPException(status_code=500, detail="DB error")

    _invalidate_response_cache()  # meta 쓰기보다 먼저(실패해도 캐시가 DB 보다 낡지 않게)

    # meta.json 동기화(rebuild 소스)
    def mutate(meta):
        changed = False
        if body.scrim_name is not None and body.scrim_name.strip():
            meta["scrim_name"] = body.scrim_name.strip(); changed = True
        if body.date is not None and body.date.strip():
            meta["date"] = body.date.strip(); changed = True
        if rn_from:
            for m in meta.get("matches", []):
                for k in ("team1_name", "team2_name", "winner", "winner_override"):
                    if m.get(k) == rn_from:
                        m[k] = rn_to; changed = True
                if m.get("result") and _rename_team_in_result(m["result"], rn_from, rn_to) != m["result"]:
                    m["result"] = _rename_team_in_result(m["result"], rn_from, rn_to); changed = True
        return changed
    resp = {"success": True, "scrim_id": scrim_id,
            "renamed": {"from": rn_from, "to": rn_to} if rn_from else None}
    if not _meta_sync(scrim_id, "patch_session", _update_meta_json, scrim_id, mutate):
        resp["meta_warning"] = "meta_sync_failed"
    return resp


# ── 매치 정보 수정 ─────────────────────────────────────────────
# 가정: 처리 순서 교환 → 치환, 교차 입력 = 이름 교환. 로그 매치 승패는 winner-override 로만.
@router.patch("/api/matches/{match_id}")
async def patch_match(match_id: str, body: MatchPatchInput):
    """매치 정보 수정: 맵·VOD(URL/오프셋/구간)·순서(match_index)·(수기 매치 한정) winner/score.
    로그 매치(source='log')의 승패 정정은 winner-override 엔드포인트 사용 — 원본 winner 불변 규칙 유지.
    match_index 변경 시 같은 세션에서 그 순번을 쓰던 매치와 자리를 맞바꾼다."""
    _raise_if_rebuilding()
    if not _DB_AVAILABLE:
        raise HTTPException(status_code=503, detail="Database not available")

    try:
        from sqlalchemy import delete as sa_delete
        async with AsyncSessionLocal() as db:
            result = await db.execute(
                select(DBMatch).where(DBMatch.id == match_id, DBMatch.deleted_at.is_(None))
            )
            m = result.scalars().first()
            if not m:
                raise HTTPException(status_code=404, detail="Match not found")

            is_manual = (m.source or "log") == "manual"
            if (body.winner is not None or body.score_t1 is not None or body.score_t2 is not None) and not is_manual:
                raise HTTPException(status_code=422,
                                    detail="로그 매치의 승패·스코어는 직접 수정할 수 없습니다 — winner-override를 사용하세요")

            # ── 팀명 정정·자리 바꾸기 ── (winner/score 검증이 최종 팀명을 쓰므로 먼저 처리)
            # 세션 편집과 달리 BASE_TEAM도 변경 허용. 처리 순서: ① swap ② rename.
            # 입력 team1/team2 는 (swap 반영 뒤) 각 슬롯의 최종 희망 이름.
            team_warning = None
            did_swap = bool(body.swap_teams)
            did_exchange = False
            i1 = body.team1_name.strip() if body.team1_name is not None else None
            i2 = body.team2_name.strip() if body.team2_name is not None else None
            p1 = p2 = None
            changed1 = changed2 = False
            if did_swap or i1 is not None or i2 is not None:
                c1, c2 = m.team1_name, m.team2_name
                p1, p2 = (c2, c1) if did_swap else (c1, c2)   # swap 후 각 슬롯 현재 이름
                f1 = i1 if i1 is not None else p1              # 최종 1팀명
                f2 = i2 if i2 is not None else p2              # 최종 2팀명
                changed1 = (i1 is not None and i1 != p1)
                changed2 = (i2 is not None and i2 != p2)
                if not f1 or not f2:
                    raise HTTPException(status_code=422, detail="팀명은 비울 수 없습니다")
                if f1 == f2:
                    raise HTTPException(status_code=422, detail="1팀명과 2팀명이 같을 수 없습니다")
                # 이름 교환 감지: 자리 바꾸기가 아니면서 두 입력이 현재 두 슬롯명과 정확히 교차
                # (i1==현재 team2, i2==현재 team1). 등록 시 1팀·2팀명을 반대로 입력한 실수를
                # 슬롯은 그대로 두고 이름 문자열만 A↔B 동시 치환으로 교정한다. swap_teams=true가
                # 함께 오면 swap 뒤 p1/p2 기준으로 재판정되어 changed1/2=0 → 이 분기에 안 들어옴.
                is_exchange = (not did_swap and i1 is not None and i2 is not None
                               and i1 == c2 and i2 == c1)
                if is_exchange:
                    await _exchange_team_names_in_match_db(db, m, c1, c2)
                    did_exchange = True
                    changed1 = changed2 = False   # rename 경로 비활성(이미 교환으로 처리)
                else:
                    # 한쪽만 자리 교차시킨 애매한 입력은 여전히 거부 — ↔ 버튼 사용 유도
                    if (changed1 and i1 == p2) or (changed2 and i2 == p1):
                        raise HTTPException(status_code=422,
                                            detail="두 팀의 자리를 바꾸려면 ↔ 자리 바꾸기 버튼을 사용하세요")
                    if did_swap:
                        await _swap_team_slots_db(db, m)      # 슬롯 교환(이름+숫자쌍)
                    if changed1:
                        await _rename_team_in_match_db(db, m, p1, i1)
                    if changed2:
                        await _rename_team_in_match_db(db, m, p2, i2)
                if BASE_TEAM not in (f1, f2):
                    team_warning = "base_team_missing"

            meta_fields = {}
            if body.map_name is not None and body.map_name.strip():
                m.map_name = body.map_name.strip(); meta_fields["map_name"] = m.map_name
            if body.winner is not None:
                w = body.winner.strip()
                # 'Draw' = 무승부(로그 매치 winner_override 표기와 동일)
                if w and w not in (m.team1_name, m.team2_name, "Draw"):
                    raise HTTPException(status_code=422,
                                        detail=f"winner must be one of ['{m.team1_name}', '{m.team2_name}', 'Draw'] or ''")
                m.winner = w; meta_fields["winner"] = w
            if body.score_t1 is not None:
                m.score_t1 = max(0, int(body.score_t1)); meta_fields["score_t1"] = m.score_t1
            if body.score_t2 is not None:
                m.score_t2 = max(0, int(body.score_t2)); meta_fields["score_t2"] = m.score_t2
            # 수기 매치: 승리 팀 미정('')이고 스코어가 입력돼 있으면 자동 판정
            # (큰 쪽 승, 동점 = Draw; 0:0은 미입력으로 보고 미정 유지). 명시 선택은 위에서 이미 반영됨.
            if is_manual and body.winner is not None and not body.winner.strip():
                s1, s2 = m.score_t1 or 0, m.score_t2 or 0
                if s1 != s2:
                    m.winner = m.team1_name if s1 > s2 else m.team2_name
                elif s1 > 0:
                    m.winner = "Draw"
                meta_fields["winner"] = m.winner
            _ws = derive_winner_source(m)
            if _ws != m.winner_source:
                m.winner_source = _ws; meta_fields["winner_source"] = _ws
            if body.video_url is not None:
                m.video_url = body.video_url.strip(); meta_fields["video_url"] = m.video_url
            if body.video_offset is not None:
                m.video_offset = max(0, int(body.video_offset)); meta_fields["video_offset"] = m.video_offset
            if body.video_start_sec is not None:
                m.video_start_sec = max(0, int(body.video_start_sec)); meta_fields["video_start_sec"] = m.video_start_sec
            if body.video_end_sec is not None:
                m.video_end_sec = max(0, int(body.video_end_sec)); meta_fields["video_end_sec"] = m.video_end_sec

            # 퍼즈 구간 전체 치환 — 로그 매치 전용. 검증: 0 ≤ start < end, 구간 겹침 금지.
            if body.pauses is not None:
                if is_manual:
                    raise HTTPException(status_code=422, detail="수기 매치에는 퍼즈 구간이 없습니다")
                cleaned = []
                for p in body.pauses:
                    s_sec, e_sec = int(p.start_sec), int(p.end_sec)
                    if s_sec < 0 or s_sec >= e_sec:
                        raise HTTPException(status_code=422,
                                            detail=f"invalid pause range: {s_sec}~{e_sec} (0 ≤ start < end)")
                    cleaned.append({"start_sec": s_sec, "end_sec": e_sec, "duration": e_sec - s_sec})
                cleaned.sort(key=lambda x: x["start_sec"])
                for a, b in zip(cleaned, cleaned[1:]):
                    if b["start_sec"] < a["end_sec"]:
                        raise HTTPException(status_code=422,
                                            detail=f"pause ranges overlap: {a['start_sec']}~{a['end_sec']} / {b['start_sec']}~{b['end_sec']}")
                await db.execute(sa_delete(DBPause).where(DBPause.match_id == match_id))
                for p in cleaned:
                    db.add(DBPause(match_id=match_id, **p))
                # meta.json 동기화 — rebuild가 m["pauses"]를 그대로 재삽입하므로 이 갱신만으로 복원됨
                meta_fields["pauses"] = cleaned

            # 라운드별 VOD 보정 — 로그 매치 전용. null = 자동(모드 기본값)으로 되돌림.
            if body.rounds_delta is not None:
                if is_manual:
                    raise HTTPException(status_code=422, detail="수기 매치에는 라운드별 VOD 보정이 없습니다")
                r_rows = (await db.execute(
                    select(DBRound).where(DBRound.match_id == match_id))).scalars().all()
                by_num = {r.round_number: r for r in r_rows}
                for rd in body.rounds_delta:
                    r_row = by_num.get(rd.round_number)
                    if not r_row:
                        raise HTTPException(status_code=422, detail=f"round {rd.round_number} not found")
                    r_row.video_delta_sec = None if rd.video_delta_sec is None else int(rd.video_delta_sec)
                # meta.json 동기화(rebuild 복원용): 매치 전체 라운드의 저장값 스냅샷
                meta_fields["rounds_delta"] = [
                    {"round_number": r.round_number, "video_delta_sec": r.video_delta_sec}
                    for r in sorted(r_rows, key=lambda x: x.round_number)
                ]

            swapped = None
            index_moves = []
            if body.match_index is not None and int(body.match_index) != m.match_index:
                new_idx = int(body.match_index)
                other = (await db.execute(
                    select(DBMatch).where(DBMatch.session_id == m.session_id,
                                          DBMatch.match_index == new_idx,
                                          DBMatch.deleted_at.is_(None)))).scalars().first()
                old_idx = m.match_index
                if other:
                    other.match_index = old_idx
                    swapped = other.id
                m.match_index = new_idx
                meta_fields["match_index"] = new_idx
                index_moves = [(old_idx, new_idx)] + ([(new_idx, old_idx)] if other else [])

            scrim_id = m.session_id
            # 원문 로그 번호는 DB 커밋 전에 옮긴다 — 실패하면 DB·meta 를 바꾸지 않고, 커밋이 실패하면 파일을 되돌린다
            try:
                moved = _renumber_match_files(scrim_id, index_moves) if index_moves else []
            except _RenumberError as e:
                raise HTTPException(status_code=500, detail=e.detail)
            try:
                await db.commit()
            except Exception:
                if _undo_file_moves(moved):
                    raise HTTPException(status_code=500, detail=RENUMBER_ROLLBACK_FAILED)
                raise
    except HTTPException:
        raise
    except Exception as e:
        tprint(f"[DB] patch_match failed: {e}")
        raise HTTPException(status_code=500, detail="DB error")

    _invalidate_response_cache()  # meta 쓰기보다 먼저(실패해도 캐시가 DB 보다 낡지 않게)
    meta_ok = True
    if meta_fields:
        meta_ok = _meta_sync(scrim_id, "patch_match", _update_match_fields_in_meta, scrim_id, match_id, meta_fields) and meta_ok
    if swapped:
        meta_ok = _meta_sync(scrim_id, "patch_match", _update_match_fields_in_meta, scrim_id, swapped, {"match_index": old_idx}) and meta_ok
    if index_moves:
        meta_ok = _meta_sync(scrim_id, "patch_match", _renumber_merge_files_in_meta, scrim_id, match_id, new_idx) and meta_ok
        if swapped:
            meta_ok = _meta_sync(scrim_id, "patch_match", _renumber_merge_files_in_meta, scrim_id, swapped, old_idx) and meta_ok
    # 팀명 변경·자리 바꾸기·이름 교환 meta 동기화(rebuild 소스). meta 팀명은 로그 원본 순서를
    # 유지하고 자리 바꾸기는 teams_swapped 플래그만 토글 — 값 기반 rename/교환은 슬롯 무관하게 적용.
    # 이름 교환은 메타 팀명 값 자체를 A↔B 로 바꾸므로 rebuild 가 플래그 없이 재파싱만으로 복원된다.
    if did_exchange:
        meta_ok = _meta_sync(scrim_id, "patch_match", _exchange_team_names_in_meta_match, scrim_id, match_id, p1, p2) and meta_ok   # p1=c1, p2=c2
    if did_swap:
        meta_ok = _meta_sync(scrim_id, "patch_match", _toggle_swap_in_meta_match, scrim_id, match_id) and meta_ok
    if changed1:
        meta_ok = _meta_sync(scrim_id, "patch_match", _rename_team_in_meta_match, scrim_id, match_id, p1, i1) and meta_ok
    if changed2:
        meta_ok = _meta_sync(scrim_id, "patch_match", _rename_team_in_meta_match, scrim_id, match_id, p2, i2) and meta_ok
    resp = {"success": True, "match_id": match_id, "updated": list(meta_fields.keys()),
            "swapped_with": swapped, "teams_swapped": did_swap,
            "exchanged_teams": did_exchange,
            "renamed_teams": bool(changed1 or changed2)}
    if team_warning:
        resp["warning"] = team_warning
    if not meta_ok:
        resp["meta_warning"] = "meta_sync_failed"
    return resp


# ── 세션 등록 완료 알림 ─────────────────────────────────────────
# complete 웹훅 중복 억제: 세션별로 마지막에 보낸(보내는 중) 본문 sha256. 같은 본문이면 다시 보내지 않고,
# 편집으로 본문이 바뀌면 다시 보낸다. 발송이 실패하면 지워서 다음 호출이 다시 보낸다. 프로세스 메모리(재시작 시 초기화).
_WEBHOOK_SENT: dict = {}


# 가정: 읽기 전용. 같은 본문의 웹훅은 프로세스당 1회(발송 실패 시 다시).
@router.post("/api/sessions/{session_id}/complete", response_model=SessionCompleteResponse)
async def complete_session(session_id: str):
    """세션 등록 완료 신호. 읽기 전용(DB·meta.json 무변경) — 같은 세션이면 같은 응답(webhook 값 제외).
    서버에는 "등록 완료" 시점이 없으므로(manual-register 1회 + upload N회를 브라우저가 순차 호출)
    호출자가 마지막 업로드 뒤에 부른다. 승패 = D1(유효 승자), 상대 = D3(BASE_TEAM 이 아닌 팀명).
    DISCORD_WEBHOOK_URL 이 비어 있으면 발송 없이 webhook:"disabled". 설정돼 있으면 발송을
    asyncio.create_task 로 분리하고 기다리지 않는다 → webhook:"queued". 같은 본문을 이미 보냈으면(프로세스 메모리,
    재시작 시 초기화) 다시 보내지 않는다 → webhook:"duplicate". 발송이 실패하면 기억을 지워 다음 호출이 다시 보낸다.
    발송 실패는 services/discord_webhook 안에서 전부 잡혀 이 응답에 영향을 주지 않는다."""
    if not _DB_AVAILABLE:
        raise HTTPException(status_code=503, detail="Database not available")
    await _raise_if_session_deleted(session_id)  # 삭제 세션 = 409, 없는 세션 = 아래 404
    try:
        from sqlalchemy.orm import selectinload as _sil
        async with AsyncSessionLocal() as db:
            result = await db.execute(
                select(DBSession)
                .where(DBSession.id == session_id, DBSession.deleted_at.is_(None))
                .options(_sil(DBSession.matches).selectinload(DBMatch.pauses))
            )
            sess = result.scalars().first()
            if not sess:
                raise HTTPException(status_code=404, detail=f"Session {session_id} not found")
            # /api/scrims 와 같은 직렬화(경량) — 삭제 매치 제외, match_index 순
            scrim = {
                "id": sess.id, "scrim_name": sess.scrim_name, "date": sess.date,
                "matches": [_db_match_to_dict(m, full=False) for m in (sess.matches or []) if m.deleted_at is None],
            }
    except HTTPException:
        raise
    except Exception as e:
        tprint(f"[DB] complete_session failed: {e}")
        raise HTTPException(status_code=500, detail="DB error")

    session = summarize_session(scrim, BASE_TEAM)
    session.pop("skipped_matches_without_base_team", None)
    url = _config.DISCORD_WEBHOOK_URL
    if not url:
        webhook = "disabled"
    else:
        content = format_session_message(scrim, BASE_TEAM)
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
        if _WEBHOOK_SENT.get(session_id) == digest:
            webhook = "duplicate"
        else:
            _WEBHOOK_SENT[session_id] = digest

            def _on_result(ok, sid=session_id, d=digest):
                if not ok and _WEBHOOK_SENT.get(sid) == d:
                    _WEBHOOK_SENT.pop(sid, None)
            schedule_webhook(url, lambda: content, on_result=_on_result)
            webhook = "queued"
    return {"status": "ok", "session": session, "webhook": webhook}


# ── 세션 단건 삭제 ─────────────────────────────────────────────
# 가정: DB 소프트 삭제가 성공해야 파일을 지운다(DB 우선).
@router.delete("/api/sessions/{scrim_id}")
async def delete_session(scrim_id: str):
    _raise_if_rebuilding()
    require_session_id(scrim_id)
    if not _DB_AVAILABLE:
        raise HTTPException(status_code=503, detail="Database not available")
    # 1. DB soft delete — 실패하면 파일은 건드리지 않고 오류로 끝낸다
    _forget: list[str] = []
    try:
        from sqlalchemy.orm import selectinload as _sil
        async with AsyncSessionLocal() as db:
            result = await db.execute(
                select(DBSession)
                .where(DBSession.id == scrim_id, DBSession.deleted_at.is_(None))
                .options(_sil(DBSession.matches))
            )
            sess = result.scalars().first()
            if not sess:
                raise HTTPException(status_code=404, detail=f"Session {scrim_id} not found")
            now = datetime.utcnow()
            sess.deleted_at = now
            for m in (sess.matches or []):
                if m.deleted_at is None:
                    m.deleted_at = now
            await db.commit()
            tprint(f"[DB] soft-delete session: {scrim_id}")
            _forget = [m.id for m in (sess.matches or [])]
    except HTTPException:
        raise
    except Exception as e:
        tprint(f"[DB] delete_session failed: {e}")
        raise HTTPException(status_code=500, detail="DB error: session not deleted")
    # 스킬 저장소 정리는 부가 작업 — 실패해도 DB 삭제는 확정이므로 파일 삭제까지 진행
    try:
        await forget_match_abilities(_forget)
    except Exception as e:
        tprint(f"[DB] delete_session forget_match_abilities failed: {e}")

    tprint(f"[DELETE] 세션 삭제: {scrim_id}  ({datetime.now().isoformat()})")
    warnings = _delete_scrim_files(scrim_id)
    _invalidate_response_cache()
    return {"success": True, "deleted_count": 1, "warnings": warnings, "failed_ids": []}


# ── 세션 배치 삭제 ─────────────────────────────────────────────
# 가정: DB 소프트 삭제가 성공해야 파일을 지운다(DB 우선, 요청 ID 대체 없음).
@router.post("/api/sessions/delete-batch")
async def delete_sessions_batch(req: BatchDeleteRequest):
    _raise_if_rebuilding()
    if not req.ids:
        raise HTTPException(status_code=400, detail="ids 배열이 비어 있습니다")
    for sid in req.ids:  # 하나라도 형식 밖이면 전체 거부(부분 삭제 없음)
        require_session_id(sid)
    if not _DB_AVAILABLE:
        raise HTTPException(status_code=503, detail="Database not available")

    deleted_ids: list[str] = []
    failed_ids: list[str] = []
    _ability_forget: list[str] = []   # 스킬 저장소에서 정리할 매치 id

    # 1. DB soft delete — 실패하면 파일 삭제 없이 오류(요청 ID 목록으로 대체하지 않는다)
    try:
        from sqlalchemy.orm import selectinload as _sil
        async with AsyncSessionLocal() as db:
            now = datetime.utcnow()
            for sid in req.ids:
                result = await db.execute(
                    select(DBSession)
                    .where(DBSession.id == sid, DBSession.deleted_at.is_(None))
                    .options(_sil(DBSession.matches))
                )
                sess = result.scalars().first()
                if sess:
                    sess.deleted_at = now
                    for m in (sess.matches or []):
                        if m.deleted_at is None:
                            m.deleted_at = now
                    deleted_ids.append(sid)
                    _ability_forget.extend(m.id for m in (sess.matches or []))
                else:
                    failed_ids.append(sid)
            await db.commit()
        tprint(f"[DB] soft-delete sessions batch: {deleted_ids}")
    except Exception as e:
        tprint(f"[DB] delete_sessions_batch failed: {e}")
        raise HTTPException(status_code=500, detail="DB error: sessions not deleted")
    # 스킬 저장소 정리는 부가 작업 — 실패해도 DB 에서 지운 세션의 파일 삭제는 진행
    try:
        await forget_match_abilities(_ability_forget)
    except Exception as e:
        tprint(f"[DB] delete_sessions_batch forget_match_abilities failed: {e}")

    tprint(f"[DELETE] 세션 배치 삭제: {deleted_ids}  ({datetime.now().isoformat()})")
    warnings: list[str] = []
    for sid in deleted_ids:
        warnings.extend(_delete_scrim_files(sid))

    _invalidate_response_cache()
    return {
        "success": len(failed_ids) == 0,
        "deleted_count": len(deleted_ids),
        "warnings": warnings,
        "failed_ids": failed_ids,
    }


# ── 매치 단건 삭제 ─────────────────────────────────────────────
# 가정: DB 소프트 삭제 + 원문 로그 삭제 + meta 항목 제거(rebuild 부활 방지).
@router.delete("/api/matches/{match_id}")
async def delete_match(match_id: str):
    _raise_if_rebuilding()
    found_scrim_id = None
    found_match_index = None

    # 1. DB soft delete
    if _DB_AVAILABLE:
        try:
            async with AsyncSessionLocal() as db:
                result = await db.execute(
                    select(DBMatch).where(DBMatch.id == match_id, DBMatch.deleted_at.is_(None))
                )
                m = result.scalars().first()
                if m:
                    found_scrim_id = m.session_id
                    found_match_index = m.match_index
                    m.deleted_at = datetime.utcnow()
                    await db.commit()
                    tprint(f"[DB] soft-delete match: {match_id}")
        except Exception as e:
            tprint(f"[DB] delete_match failed: {e}")
            raise HTTPException(status_code=500, detail="DB error: match not deleted")
        # 스킬 저장소 정리는 부가 작업 — 실패해도 DB 삭제는 확정이므로 파일 삭제까지 진행(일괄 삭제와 같은 구조)
        if found_scrim_id:
            try:
                await forget_match_abilities([match_id])
            except Exception as e:
                tprint(f"[DB] delete_match forget_match_abilities failed: {e}")

    if not found_scrim_id:
        raise HTTPException(status_code=404, detail=f"Match {match_id} not found")
    warnings: list[str] = []

    tprint(f"[DELETE] 매치 삭제: {match_id} (scrim={found_scrim_id}, index={found_match_index})  ({datetime.now().isoformat()})")
    warnings.extend(_delete_match_file(found_scrim_id, found_match_index))
    _invalidate_response_cache()
    resp = {"success": True, "deleted_count": 1, "warnings": warnings, "failed_ids": []}
    if not _meta_sync(found_scrim_id, "delete_match", _remove_matches_from_meta, found_scrim_id, [match_id]):
        resp["meta_warning"] = "meta_sync_failed"
    return resp


# ── 매치 배치 삭제 ─────────────────────────────────────────────
# 가정: DB 소프트 삭제 + 원문 로그 삭제 + meta 항목 제거(세션별 1회).
@router.post("/api/matches/delete-batch")
async def delete_matches_batch(req: BatchDeleteRequest):
    _raise_if_rebuilding()
    if not req.ids:
        raise HTTPException(status_code=400, detail="ids 배열이 비어 있습니다")

    # [(scrim_id, match_index, match_id)]
    db_deleted: list[tuple[str, int, str]] = []
    failed_ids: list[str] = []

    # 1. DB soft delete
    if _DB_AVAILABLE:
        try:
            async with AsyncSessionLocal() as db:
                now = datetime.utcnow()
                for mid in req.ids:
                    result = await db.execute(
                        select(DBMatch).where(DBMatch.id == mid, DBMatch.deleted_at.is_(None))
                    )
                    m = result.scalars().first()
                    if m:
                        m.deleted_at = now
                        db_deleted.append((m.session_id, m.match_index, mid))
                    else:
                        failed_ids.append(mid)
                await db.commit()
            tprint(f"[DB] soft-delete matches batch: {[x[2] for x in db_deleted]}")
        except Exception as e:
            tprint(f"[DB] delete_matches_batch failed: {e}")
            raise HTTPException(status_code=500, detail="DB error: matches not deleted")
        # 스킬 저장소 정리는 부가 작업 — 실패해도 DB 에서 지운 매치의 파일 삭제·응답은 DB 결과 기준
        try:
            await forget_match_abilities([x[2] for x in db_deleted])
        except Exception as e:
            tprint(f"[DB] delete_matches_batch forget_match_abilities failed: {e}")

    warnings: list[str] = []
    tprint(f"[DELETE] 매치 배치 삭제: {[x[2] for x in db_deleted]}  ({datetime.now().isoformat()})")
    for scrim_id, match_index, _ in db_deleted:
        if scrim_id and match_index is not None:
            warnings.extend(_delete_match_file(scrim_id, match_index))

    _invalidate_response_cache()
    by_session: dict = {}
    for scrim_id, _idx, mid in db_deleted:
        if scrim_id:
            by_session.setdefault(scrim_id, []).append(mid)
    meta_ok = True
    for scrim_id, mids in by_session.items():
        meta_ok = _meta_sync(scrim_id, "delete_matches_batch", _remove_matches_from_meta, scrim_id, mids) and meta_ok
    resp = {
        "success": len(failed_ids) == 0,
        "deleted_count": len(db_deleted),
        "warnings": warnings,
        "failed_ids": failed_ids,
    }
    if not meta_ok:
        resp["meta_warning"] = "meta_sync_failed"
    return resp
