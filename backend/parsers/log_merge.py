# -*- coding: utf-8 -*-
"""parsers/log_merge.py — 워크숍 재시작으로 갈린 호위·혼합 로그를 한 매치 로그로 잇는다(텍스트 → 텍스트).

워크숍 버그로 호위·혼합 맵은 라운드가 끝날 때마다 재시작해야 해서 한 맵의 로그가 여러 파일로 나뉜다.
재시작 뒤 로그는 새 매치처럼 기록된다: [hh:mm:ss]·게임 시각이 0, 라운드 번호 1, match_start 재기록,
슬롯(1팀·2팀)이 바뀔 수 있고 선수가 붙은 줄은 처음 몇 초 옛 슬롯으로 찍힌다, player_stat 누적값이 0 부터.
이 모듈은 그 파일들을 '한 번도 끊기지 않은 로그'와 같은 모양으로 이어 붙인다 — 결과를 파서에 그대로 넘기면
파서·calculate_pure_stats·−2초 보정·사전 검사·스킬 추출이 무수정으로 돈다.

순수 함수(파일·DB·config 접근 없음). 같은 입력(텍스트·파일 이름·drift_sec)이면 같은 결과(재구축 재현용).
줄 필드 위치는 log_parser 와 같이 '이벤트명 칸(parts[1]) 기준 +n' 으로 적는다.
"""
import math
import re
import json
import hashlib
from datetime import datetime

MERGE_VERSION = 1
MAX_UPLOAD_PARTS = 2   # API·화면이 받는 개수. 모듈은 N 개를 앞에서부터 차례로 잇는다.

# match_start +3 모드 값(한국어·영어 클라이언트)
SUPPORTED_MODES = {"호위", "화물", "혼합", "Escort", "Hybrid"}

_FILE_TIME_RE = re.compile(r"Log-(\d{4})-(\d{2})-(\d{2})-(\d{2})-(\d{2})-(\d{2})")
_TS_RE = re.compile(r"^\[(\d{1,2}):(\d{2}):(\d{2})\]")

# +2 칸이 라운드 번호인 이벤트(재시작 로그는 1 부터 다시 센다 → 앞 로그 라운드 수만큼 더한다)
_ROUND_FIELD_EVENTS = {"round_start", "round_end", "setup_complete", "objective_updated", "objective_captured",
                       "point_captured", "payload_progress", "point_progress", "player_stat"}
# 잘라 낼 '다음 라운드 준비 구간'에 있으면 안 되는 이벤트 — 있으면 라운드가 이미 진행된 것(라운드 도중 재시작)
_PLAYED_EVENTS = {"setup_complete", "kill", "round_end", "match_end", "player_stat", "objective_updated",
                  "objective_captured", "point_captured", "payload_progress", "point_progress"}

# player_stat 누적 필드 병합 규칙(+n). 그 밖의 +6~+38 은 더한다.
STAT_FIRST, STAT_LAST = 6, 38
STAT_MAX_FIELDS = {21}                    # 멀티킬 최고
# 비율 필드 → 가중치(분모) 필드. 가중 평균 = 두 로그의 비율을 각자 분모로 가중. 분모는 원본 로그 값으로 확인한 정의.
STAT_RATIO_WEIGHTS = {
    28: (33,),       # 치명타 명중률 = 치명타(+27) / 명중(+33)
    29: (35,),       # 저격 명중률 = 저격 명중(+36) / 저격 발사(+35)
    30: (36,),       # 저격 치명타 명중률 — 분모 저격 명중(+36)
    37: (33, 34),    # 무기 명중률 = 명중(+33) / (명중 + 빗나감(+34))
}


class MergeError(Exception):
    """병합 불가. code = 화면 문구 키(merge_*), params = 문구에 넣을 값."""

    def __init__(self, code: str, **params):
        super().__init__(code)
        self.code = code
        self.params = params

    def to_detail(self) -> dict:
        return {"code": self.code, "params": self.params}


def file_time(name: str):
    """워크숍 로그 파일 이름(Log-YYYY-MM-DD-HH-MM-SS)의 기록 시각. 없으면 None."""
    m = _FILE_TIME_RE.search(name or "")
    if not m:
        return None
    try:
        return datetime(*(int(x) for x in m.groups()))
    except ValueError:
        return None


def _ts_sec(line: str):
    m = _TS_RE.match(line)
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3)) if m else None


def _ts_str(sec: int) -> str:
    return f"[{sec // 3600:02d}:{sec % 3600 // 60:02d}:{sec % 60:02d}]"


def _num(s):
    try:
        x = float(s)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None   # nan·inf 는 숫자로 보지 않는다(int()·_fmt 가 예외)


def _fmt(x: float) -> str:
    """로그와 같은 표기: 정수면 정수, 아니면 소수 둘째 자리."""
    return str(int(round(x))) if abs(x - round(x)) < 1e-9 else f"{x:.2f}"


def _event(parts) -> str:
    ev = parts[1].strip() if len(parts) > 1 else ""
    return "kill" if ev == "****" else ev   # 한국어 로그의 킬 표기(파서도 **** → kill)


def peek_map_mode(text: str) -> tuple:
    """첫 match_start 의 (맵, 모드). 없으면 (None, None)."""
    for line in text.splitlines():
        parts = line.split(",")
        if _event(parts) == "match_start" and len(parts) > 4:
            return parts[3].strip(), parts[4].strip()
    return None, None


class _Log:
    """로그 한 개 요약(판별·병합에 쓰는 값만)."""

    def __init__(self, text: str, name: str):
        self.name = name
        self.lines = text.splitlines()
        self.sha256 = hashlib.sha256(text.encode("utf-8")).hexdigest()
        self.started_at = file_time(name)
        self.map = self.mode = None
        self.labels = None            # match_start 의 (1번 슬롯 라벨, 2번 슬롯 라벨)
        self.round_starts = []        # (줄 번호, 라운드, 게임 시각, parts)
        self.round_ends = []          # (줄 번호, 라운드, 게임 시각, parts)
        self.has_match_end = False
        self.last_ts = 0
        self.roster = {}              # 선수 → player_stat 라벨(마지막 값)
        self.last_stats = {}          # (라벨, 선수, 영웅) → 마지막 player_stat parts
        for i, line in enumerate(self.lines):
            t = _ts_sec(line)
            if t is not None and t > self.last_ts:
                self.last_ts = t
            parts = line.split(",")
            ev = _event(parts)
            if ev == "match_start" and self.labels is None and len(parts) > 6:
                self.map, self.mode = parts[3].strip(), parts[4].strip()
                self.labels = (parts[5].strip(), parts[6].strip())
            # round_end 는 점수 두 칸(+4·+5)까지 유한한 숫자여야 파서가 읽는다 — 아니면 파서처럼 건너뛴다
            elif ev in ("round_start", "round_end") and len(parts) > (6 if ev == "round_end" else 3):
                r, g = _num(parts[3]), _num(parts[2])
                if r is None or g is None:
                    continue
                if ev == "round_end" and (_num(parts[5]) is None or _num(parts[6]) is None):
                    continue
                (self.round_starts if ev == "round_start" else self.round_ends).append((i, int(r), g, parts))
            elif ev == "match_end":
                self.has_match_end = True
            elif ev == "player_stat" and len(parts) > STAT_LAST + 1:
                label, player, hero = parts[4].strip(), parts[5].strip(), parts[6].strip()
                self.roster[player] = label
                self.last_stats[(label, player, hero)] = parts
        if self.labels is None:
            self.labels = ("1팀", "2팀")

    def interrupted_index(self):
        """마지막 round_end 뒤에 찍힌 다음 라운드 round_start(재시작으로 끊긴 준비 구간 시작) 줄 번호, 없으면 None."""
        if not self.round_ends:
            return None
        last_i, last_r = self.round_ends[-1][0], self.round_ends[-1][1]
        for i, r, _g, _p in self.round_starts:
            if i > last_i and r > last_r:
                return i
        return None


def _check_supported(log: _Log):
    if log.mode not in SUPPORTED_MODES:
        raise MergeError("merge_mode_unsupported", name=log.name, mode=log.mode or "")


def _order(logs: list) -> tuple:
    """파일 시각 순으로 정렬. 내용(끊긴 준비 구간이 있는 로그 = 앞)이 시각 순서와 어긋나면 거부.
    반환: (정렬된 로그, 순서를 바꿨는지)."""
    order = sorted(range(len(logs)), key=lambda k: logs[k].started_at)
    if len({lg.started_at for lg in logs}) != len(logs):
        raise MergeError("merge_order", reason="same_time")
    ordered = [logs[k] for k in order]
    # 내용 신호: 마지막을 뺀 로그는 '다음 라운드 준비 구간에서 끊긴' 로그여야 자연스럽다.
    # 끊긴 로그가 끊기지 않은 로그 뒤에 오면 시각과 내용이 서로 다른 순서를 가리키는 것 → 거부.
    # (모두 끊겼거나 모두 안 끊겼으면 내용으로는 순서를 알 수 없음 → 시각 순서를 따른다)
    flags = [lg.interrupted_index() is not None for lg in ordered]
    for a, b in zip(flags, flags[1:]):
        if not a and b:
            raise MergeError("merge_order", reason="content")
    return ordered, order != list(range(len(logs)))


def merge_restart_logs(parts: list, drift_sec: float = 0) -> tuple:
    """parts = [(로그 텍스트, 원본 파일 이름), ...] (2개 이상, 순서 무관 — 파일 시각으로 정렬).
    drift_sec = 분석기가 라운드 전환마다 영상 링크에 자동으로 더하는 초(config.ROUND_TRANSITION_DRIFT_SEC[모드]).
    반환 (병합 텍스트, info). 병합할 수 없으면 MergeError."""
    if len(parts) < 2:
        raise MergeError("merge_too_few")
    logs = [_Log(text, name) for text, name in parts]
    no_time = [lg.name for lg in logs if lg.started_at is None]
    if no_time:
        raise MergeError("merge_no_file_time", names=no_time)
    if len({lg.sha256 for lg in logs}) != len(logs):
        raise MergeError("merge_same_file")
    for lg in logs:
        _check_supported(lg)
    first = logs[0]
    for lg in logs[1:]:
        if (lg.map, lg.mode) != (first.map, first.mode):
            raise MergeError("merge_map_mismatch", map1=first.map or "", map2=lg.map or "")

    ordered, reordered = _order(logs)
    base = ordered[0]
    lines = list(base.lines)
    seams = []
    warnings = []
    for nxt in ordered[1:]:
        acc = _Log("\n".join(lines), base.name)   # 지금까지 이은 로그(라벨은 첫 로그 기준)
        seam = _merge_pair(acc, nxt, base.started_at, drift_sec)
        lines = seam.pop("lines")
        warnings.extend(seam.get("warnings", []))
        seams.append(seam)

    text = "\n".join(lines) + "\n"
    info = {
        "version": MERGE_VERSION,
        "drift_sec": drift_sec,
        "reordered": reordered,
        "parts": [{"name": lg.name, "sha256": lg.sha256,
                   "started_at": lg.started_at.isoformat(timespec="seconds")} for lg in ordered],
        "seams": seams,
        # 로그 구간(=원본 파일) 시작점. log_from_sec = 병합본 [hh:mm:ss] 좌표, wall_from_sec = 첫 파일 기준 실제 경과(파일 시각 차).
        # 영상 링크는 이벤트가 속한 구간 안에서 시작한 퍼즈만 더한다(link_segments 참고).
        "segments": [{"log_from_sec": 0, "wall_from_sec": 0}]
                    + [{"log_from_sec": s["wall_shift_sec"], "wall_from_sec": s["file_gap_sec"]} for s in seams],
        "warnings": warnings,
        "merged_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
    }
    return text, info


def summary_for_db(info: dict) -> dict:
    """matches.log_merge(DB)·응답에 싣는 요약 — 화면 표시와 영상 링크 구간 계산에 필요한 값만."""
    return {
        "parts": len(info["parts"]),
        "names": [p["name"] for p in info["parts"]],
        "reordered": info["reordered"],
        "drift_sec": info["drift_sec"],
        "wall_shift_sec": [s["wall_shift_sec"] for s in info["seams"]],
        "labels_flipped": [s["labels_flipped"] for s in info["seams"]],
        "segments": info["segments"],
        "warnings": info["warnings"],
    }


# log_parser 의 이벤트 timestamp = max(0, 로그 시각 − 2) (영상 리드). 구간 판정도 같은 좌표로 비교하려고 같은 값을 쓴다.
EVENT_LEAD_SEC = 2


def link_segments(summary) -> "list | None":
    """영상 링크 계산(프론트 buildVideoLink)용 구간 목록. 단일 로그(요약 없음·구간 1개)면 None — 응답에 키를 싣지 않는다.
    ts_from = 이 구간 이벤트의 timestamp 하한(파서 리드 반영), wall_from_sec = 첫 로그 시작부터 이 구간 시작까지 실제 초."""
    segs = (summary or {}).get("segments") or []
    if len(segs) < 2:
        return None
    return [{"ts_from": max(0, s["log_from_sec"] - EVENT_LEAD_SEC) if i else 0, "wall_from_sec": s["wall_from_sec"]}
            for i, s in enumerate(segs)]


def merge_fields_from_column(raw, *, summary: bool = False) -> dict:
    """matches.log_merge(JSON 텍스트) → 응답에 덧붙일 키. 단일 로그면 {} — 병합하지 않은 매치의 응답은 예전과 같다.
    log_segments = 영상 링크 구간(buildVideoLink 입력), summary=True 면 화면 표시용 log_merge 요약도."""
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    out = {"log_merge": data} if summary else {}
    segs = link_segments(data)
    if segs:
        out["log_segments"] = segs
    return out


def _merge_pair(acc: _Log, nxt: _Log, base_time: datetime, drift_sec: float) -> dict:
    # ── 앞 로그 검사 ──
    if acc.has_match_end:
        raise MergeError("merge_first_has_match_end", name=acc.name)
    if not acc.round_ends:
        raise MergeError("merge_first_no_round_end", name=acc.name)
    _ei, r_done, game_shift, end_parts = acc.round_ends[-1]
    cut = acc.interrupted_index()
    dropped = acc.lines[cut:] if cut is not None else []
    played = sorted({_event(l.split(",")) for l in dropped} & _PLAYED_EVENTS)
    if played:
        raise MergeError("merge_first_round_played", name=acc.name, events=played)
    head = acc.lines[:cut] if cut is not None else list(acc.lines)
    cut_start = acc.lines[cut].split(",") if cut is not None else None

    # ── 뒤 로그 검사 ──
    if not nxt.round_starts or nxt.round_starts[0][1] != 1 or nxt.round_starts[0][2] != 0:
        raise MergeError("merge_second_not_fresh", name=nxt.name)
    if not nxt.last_stats:
        raise MergeError("merge_second_no_stats", name=nxt.name)
    gap = int((nxt.started_at - base_time).total_seconds())
    if gap < acc.last_ts:
        raise MergeError("merge_time_overlap", name=nxt.name, gap_sec=gap, first_last_sec=acc.last_ts)

    # ── 슬롯 방향: 양쪽 로그에 모두 있는 선수로만 판정 ──
    a1, a2 = acc.labels
    b1, b2 = nxt.labels
    slot_a = {a1: 1, a2: 2}
    slot_b = {b1: 1, b2: 2}
    common = sorted(p for p in nxt.roster if p in acc.roster
                    and slot_a.get(acc.roster[p]) and slot_b.get(nxt.roster[p]))
    if not common:
        raise MergeError("merge_team_ambiguous", reason="no_common_players")
    same = [p for p in common if slot_a[acc.roster[p]] == slot_b[nxt.roster[p]]]
    if same and len(same) != len(common):
        raise MergeError("merge_team_ambiguous", reason="mixed",
                         same=same, flipped=[p for p in common if p not in same])
    flipped = not same
    slot_map = {b1: a2, b2: a1} if flipped else {b1: a1, b2: a2}

    # 끊긴 준비 구간의 공격 팀(앞 로그 라벨) = 뒤 로그 첫 라운드 공격 팀(슬롯 변환) 이어야 한다
    nxt_attacker = slot_map.get(nxt.round_starts[0][3][4].strip()) if len(nxt.round_starts[0][3]) > 4 else None
    if cut_start is not None and len(cut_start) > 4 and nxt_attacker is not None \
            and cut_start[4].strip() != nxt_attacker:
        raise MergeError("merge_attacker_mismatch", expected=cut_start[4].strip(), got=nxt_attacker)

    warnings = []
    new_players = sorted(p for p in nxt.roster if p not in acc.roster)
    gone_players = sorted(p for p in acc.roster if p not in nxt.roster)
    if new_players or gone_players:
        warnings.append({"code": "merge_roster_changed", "params": {"added": new_players, "removed": gone_players}})

    s1_prev, s2_prev = _num(end_parts[5]) or 0, _num(end_parts[6]) or 0
    wall_shift = gap - int(round(drift_sec * r_done))
    first_round_start = True
    body = []
    for line in nxt.lines:
        parts = line.split(",")
        ev = _event(parts)
        if ev == "match_start":
            continue
        t = _ts_sec(line)
        if t is None or len(parts) < 3:   # 형식 밖 줄은 그대로(파서도 건너뛴다)
            body.append(line)
            continue
        parts[0] = _ts_str(t + wall_shift) + line[_TS_RE.match(line).end():].split(",", 1)[0]
        # 팀 라벨: 바로 뒤 칸이 앞 로그 명단의 선수면 그 선수의 앞 로그 라벨, 아니면 슬롯 변환
        for j in range(2, len(parts)):
            v = parts[j].strip()
            if v in slot_map:
                nxt_name = parts[j + 1].strip() if j + 1 < len(parts) else ""
                parts[j] = _keep_pad(parts[j], acc.roster.get(nxt_name) or slot_map[v])
        g = _num(parts[2])
        if g is not None:
            parts[2] = _fmt(g + game_shift)
        if ev in _ROUND_FIELD_EVENTS and len(parts) > 3:
            r = _num(parts[3])
            if r is not None:
                parts[3] = _fmt(r + r_done)
        if ev == "round_start" and first_round_start:
            first_round_start = False
            if cut_start is not None and len(cut_start) > 5:   # 공격 팀 뒤 필드는 끊긴 준비 구간 값(연속 로그와 같게)
                parts = parts[:5] + cut_start[5:]
        elif ev == "round_end" and len(parts) > 6:
            parts[5], parts[6] = _add_score(parts[5], parts[6], flipped, s1_prev, s2_prev)
        elif ev == "match_end":
            nums = [k for k in range(3, len(parts)) if _num(parts[k]) is not None]
            if len(nums) >= 2:
                k1, k2 = nums[-2], nums[-1]
                parts[k1], parts[k2] = _add_score(parts[k1], parts[k2], flipped, s1_prev, s2_prev)
        elif ev == "player_stat" and len(parts) > STAT_LAST + 1:
            prev = acc.last_stats.get((parts[4].strip(), parts[5].strip(), parts[6].strip()))
            if prev is not None:
                _add_stats(parts, prev)
        body.append(",".join(parts))

    return {
        "lines": head + body,
        "file_gap_sec": gap,
        "wall_shift_sec": wall_shift,
        "game_shift_sec": game_shift,
        "round_offset": r_done,
        "labels_flipped": flipped,
        "dropped_lines": len(dropped),
        "warnings": warnings,
    }


def _keep_pad(token: str, value: str) -> str:
    lead = token[: len(token) - len(token.lstrip())]
    trail = token[len(token.rstrip()):]
    return f"{lead}{value}{trail}"


def _add_score(a: str, b: str, flipped: bool, s1_prev: float, s2_prev: float):
    x, y = _num(a), _num(b)
    if x is None or y is None:
        return a, b
    if flipped:
        x, y = y, x
    return _fmt(x + s1_prev), _fmt(y + s2_prev)


def _add_stats(parts: list, prev: list):
    """뒤 로그 player_stat(누적, 0 부터) 에 앞 로그 마지막 값을 얹는다 — 연속 로그의 누적값과 같게."""
    cur = {k: _num(parts[1 + k]) for k in range(STAT_FIRST, STAT_LAST + 1)}
    old = {k: _num(prev[1 + k]) for k in range(STAT_FIRST, STAT_LAST + 1)}
    for k in range(STAT_FIRST, STAT_LAST + 1):
        c, o = cur[k], old[k]
        if c is None or o is None:   # 숫자가 아니면 뒤 로그 값 그대로
            continue
        if k in STAT_MAX_FIELDS:
            v = max(c, o)
        elif k in STAT_RATIO_WEIGHTS:
            wc = sum(cur[w] or 0 for w in STAT_RATIO_WEIGHTS[k])
            wo = sum(old[w] or 0 for w in STAT_RATIO_WEIGHTS[k])
            v = (o * wo + c * wc) / (wo + wc) if (wo + wc) > 0 else 0.0
        else:
            v = c + o
        parts[1 + k] = _fmt(v)
