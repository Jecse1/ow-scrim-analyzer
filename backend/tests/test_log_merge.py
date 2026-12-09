# -*- coding: utf-8 -*-
"""parsers/log_merge — 재시작으로 갈린 로그 병합.

핵심: 끊기지 않은 가상 로그를 재시작처럼 나눴다가(restart_logs.split_restart) 다시 합치면,
파서·calculate_pure_stats 결과가 원래 로그와 같다. 병합 불가 조건은 코드별로 거부.
"""
import copy
import json

import pytest

from parsers.log_merge import (MergeError, link_segments, merge_restart_logs, summary_for_db,
                               STAT_RATIO_WEIGHTS, _add_stats)
from parsers.log_parser import parse_overwatch_log
from services.stats import calculate_pure_stats
from restart_logs import continuous, split_restart

DRIFT = 4
T1, T2 = "Team A", "Team Z"


def _analyze(text):
    parsed = parse_overwatch_log(text, custom_t1=T1, custom_t2=T2)
    target = {}
    calculate_pure_stats(parsed, target, match_label="test")
    return parsed, target


def _norm(target):
    """비교용: 분석 결과 전체(JSON 왕복)."""
    return json.loads(json.dumps(target, ensure_ascii=False, sort_keys=True, default=str))


def _merge(parts, drift=DRIFT):
    return merge_restart_logs(parts, drift_sec=drift)


# ── 나눴다가 다시 합치면 같다 ────────────────────────────────────────────────────
@pytest.mark.parametrize("flip", [True, False])
@pytest.mark.parametrize("match_end", [False, True])
def test_roundtrip_two_parts(flip, match_end):
    cont = continuous(rounds=2, match_end=match_end)
    parts = split_restart(cont, flip=flip, drift=DRIFT)
    merged, info = _merge(parts)
    p_cont, t_cont = _analyze(cont)
    p_m, t_m = _analyze(merged)
    assert _norm(t_m) == _norm(t_cont)
    # 이벤트(시각·게임 시각·팀·선수)도 같다 — 영상 링크 입력 그대로
    ev = lambda p: [(e["event_type"], e["timestamp"], e["game_timestamp"], e.get("player_team"), e.get("player_name"),
                     e.get("target_team"), e.get("winner"), e.get("attacker"), e.get("round_number"))
                    for e in p["events"]]
    assert ev(p_m) == ev(p_cont)
    assert p_m["round_scores"] == p_cont["round_scores"]
    seam = info["seams"][0]
    assert seam["labels_flipped"] is flip
    assert seam["round_offset"] == 1 and seam["dropped_lines"] == 2
    assert seam["wall_shift_sec"] == seam["file_gap_sec"] - DRIFT
    assert info["reordered"] is False


def test_roundtrip_reversed_input_is_reordered():
    cont = continuous()
    parts = split_restart(cont)
    merged_fwd, _ = _merge(parts)
    merged_rev, info = _merge(list(reversed(parts)))
    assert merged_rev == merged_fwd and info["reordered"] is True


def test_roundtrip_three_parts_chain():
    cont = continuous(rounds=3)
    parts = split_restart(cont, at_rounds=(2, 3))
    assert len(parts) == 3
    merged, info = _merge(parts)
    assert _norm(_analyze(merged)[1]) == _norm(_analyze(cont)[1])
    assert [s["round_offset"] for s in info["seams"]] == [1, 2]
    # 구간 3개: 로그 시계 시작점(병합본 좌표)·실제 경과
    assert len(info["segments"]) == 3
    assert [s["log_from_sec"] for s in info["segments"][1:]] == [s["wall_shift_sec"] for s in info["seams"]]


def test_pre_move_lines_get_player_label():
    """뒤 파일 초반 '옮겨지기 전' 줄(옛 슬롯)도 선수 기준으로 첫 로그 라벨이 된다."""
    cont = continuous()
    parts = split_restart(cont, flip=True, pre_move=4)
    merged, _ = _merge(parts)
    spawns = [l.split(",") for l in merged.splitlines() if ",hero_spawn," in l]
    for q in spawns:
        assert q[3] == ("1팀" if q[4].startswith("A") else "2팀"), q


def test_deterministic():
    parts = split_restart(continuous())
    a = _merge(parts)
    b = _merge(copy.deepcopy(parts))
    assert a[0] == b[0] and a[1]["merged_sha256"] == b[1]["merged_sha256"]


def test_damage_lines_kept():
    """D6: damage·healing 줄은 그대로 둔다(파서는 읽지 않음)."""
    cont = continuous()
    merged, _ = _merge(split_restart(cont))
    assert merged.count(",damage,") == cont.count(",damage,")


# ── player_stat 필드 규칙 ─────────────────────────────────────────────────────
def _stat_line(vals: dict) -> list:
    q = ["[00:00:00] ", "player_stat", "100", "1", "1팀", "A1", "라인하르트"]
    q += [str(vals.get(k, 0)) for k in range(6, 39)]
    return q


def test_add_stats_rules():
    prev = _stat_line({6: 3, 21: 2, 27: 10, 33: 100, 28: 0.1, 32: 200, 34: 100, 37: 0.5, 35: 4, 36: 2, 29: 0.5,
                       30: 0.5, 38: 300})
    cur = _stat_line({6: 2, 21: 1, 27: 30, 33: 100, 28: 0.3, 32: 300, 34: 300, 37: 0.25, 35: 0, 36: 0, 29: 0,
                      30: 0, 38: 200.5})
    _add_stats(cur, prev)
    v = {k: float(cur[1 + k]) for k in range(6, 39)}
    assert v[6] == 5 and v[38] == 500.5            # 더함(플레이 시간 포함)
    assert v[21] == 2                               # 멀티킬 최고 = 최댓값
    assert v[28] == pytest.approx(0.2)              # 치명타 명중률: 명중 수(100·100) 가중
    assert v[37] == pytest.approx((0.5 * 200 + 0.25 * 400) / 600, abs=0.006)   # 무기 명중률: 명중+빗나감 가중
    assert v[29] == pytest.approx(0.5)              # 저격 명중률: 뒤 로그 저격 발사 0 → 앞 값
    assert set(STAT_RATIO_WEIGHTS) == {28, 29, 30, 37}


# ── 영상 링크 구간 ───────────────────────────────────────────────────────────
def test_link_segments():
    merged, info = _merge(split_restart(continuous()))
    s = summary_for_db(info)
    segs = link_segments(s)
    gap = info["seams"][0]["file_gap_sec"]
    shift = info["seams"][0]["wall_shift_sec"]
    assert segs == [{"ts_from": 0, "wall_from_sec": 0}, {"ts_from": shift - 2, "wall_from_sec": gap}]
    assert link_segments({"segments": [{"log_from_sec": 0, "wall_from_sec": 0}]}) is None
    assert link_segments(None) is None
    # 뒤 구간 첫 줄(round_start)의 이벤트 timestamp(−2 리드)는 뒤 구간에 든다
    p, _t = _analyze(merged)
    rs2 = [e for e in p["events"] if e["event_type"] == "round_start" and e["round_number"] == 2][0]
    assert rs2["timestamp"] >= segs[1]["ts_from"]
    last1 = max(e["timestamp"] for e in p["events"] if e["game_timestamp"] <= 200 and e["event_type"] != "round_start"
                or (e["event_type"] == "round_start" and e["round_number"] == 1))
    assert last1 < segs[1]["ts_from"]


# ── 병합 불가 ────────────────────────────────────────────────────────────────
def _code(parts):
    with pytest.raises(MergeError) as ei:
        _merge(parts)
    return ei.value.code


def _sub(text, old, new, count=1):
    assert old in text, old
    return text.replace(old, new, count)


def test_short_round_end_is_skipped_like_parser():
    # 점수 칸이 잘린 round_end 는 파서처럼 건너뛴다 — 끊긴 라운드 끝이 없으면 MergeError(422), IndexError(500) 아님
    (a, na), (b, nb) = split_restart(continuous())
    a = _sub(a, "[00:04:00] ,round_end,200,1,1팀,2,0,0,0,0", "[00:04:00] ,round_end,200,1,1팀")
    assert _code([(a, na), (b, nb)]) == "merge_first_no_round_end"


def _nan_score(text, which):
    """which 번째(0부터) round_end 의 1팀 점수 칸을 nan 으로."""
    ls = text.splitlines()
    i = [k for k, l in enumerate(ls) if ",round_end," in l][which]
    q = ls[i].split(",")
    q[5] = "nan"
    ls[i] = ",".join(q)
    return "\n".join(ls) + "\n"


def test_round_end_with_nan_score_is_skipped_like_parser():
    # 점수가 숫자가 아닌 round_end 는 파서처럼 라운드 끝으로 보지 않는다 — 앞 점수를 0 으로 잘못 더하지 않게
    # (1) 앞 파일의 유일한 round_end 가 nan → 끊긴 라운드 끝이 없음
    (a, na), (b, nb) = split_restart(continuous())
    assert _code([(_nan_score(a, -1), na), (b, nb)]) == "merge_first_no_round_end"
    # (2) 마지막 round_end 만 nan, 앞 라운드는 정상 → 그 뒤 라운드가 이미 진행됨
    (a, na), (b, nb) = split_restart(continuous(rounds=3), at_rounds=(3,))
    assert _code([(_nan_score(a, -1), na), (b, nb)]) == "merge_first_round_played"
    # (3) 앞 라운드 round_end 만 nan, 마지막은 정상 → 병합. 같은 줄이 든 연속 로그와 결과가 같다
    cont = continuous(rounds=3, match_end=True)
    (a, na), (b, nb) = split_restart(cont, at_rounds=(3,))
    merged, _info = _merge([(_nan_score(a, 0), na), (b, nb)])
    assert _norm(_analyze(merged)[1]) == _norm(_analyze(_nan_score(cont, 0))[1])


def test_non_finite_numbers_do_not_crash():
    # 게임 시각이 nan 인 줄은 파서처럼 값 그대로 두고 병합한다(ValueError 로 500 이 나지 않게)
    (a, na), (b, nb) = split_restart(continuous())
    b = _sub(b, "[00:00:05] ,hero_spawn,0,1팀,A1,", "[00:00:05] ,hero_spawn,nan,1팀,A1,")
    merged, _info = _merge([(a, na), (b, nb)])
    assert ",hero_spawn,nan," in merged
    # 라운드 번호가 nan 인 round_start 는 파서처럼 라운드 줄로 보지 않는다
    (a, na), (b, nb) = split_restart(continuous())
    a2 = a + "[00:04:03] ,round_start,0,nan,1팀,0,0,0\n"
    try:
        _merge([(a2, na), (b, nb)])
    except MergeError:
        pass


def test_reject_no_file_time():
    (a, na), (b, nb) = split_restart(continuous())
    assert _code([(a, "first.txt"), (b, nb)]) == "merge_no_file_time"


def test_reject_same_file():
    (a, na), _ = split_restart(continuous())
    assert _code([(a, na), (a, na.replace("10-00-00", "10-30-00"))]) == "merge_same_file"


def test_reject_mode_and_map():
    (a, na), (b, nb) = split_restart(continuous())
    assert _code([(a.replace("도라도,호위", "리장 타워,쟁탈"), na), (b.replace("도라도,호위", "리장 타워,쟁탈"), nb)]) \
        == "merge_mode_unsupported"
    assert _code([(a, na), (b.replace("도라도,호위", "66번 국도,호위"), nb)]) == "merge_map_mismatch"


def test_reject_order_contradiction():
    """파일 시각은 뒤 파일이 먼저인데, 내용(끊긴 준비 구간)은 앞 파일이 먼저 → 거부."""
    (a, na), (b, nb) = split_restart(continuous())
    assert _code([(a, nb), (b, na)]) == "merge_order"


def test_reject_first_has_match_end_and_no_round_end():
    (a, na), (b, nb) = split_restart(continuous())
    with_end = a + "[00:05:00] ,match_end,200,1,2,0\n"
    assert _code([(with_end, na), (b, nb)]) == "merge_first_has_match_end"
    no_end = "\n".join(l for l in a.splitlines() if ",round_end," not in l) + "\n"
    assert _code([(no_end, na), (b, nb)]) == "merge_first_no_round_end"


def test_reject_round_played_in_first():
    (a, na), (b, nb) = split_restart(continuous())
    played = a + "[00:04:08] ,****,201,1팀,A1,라인하르트,2팀,B1,윈스턴,Primary Fire,10.0,0,0\n"
    assert _code([(played, na), (b, nb)]) == "merge_first_round_played"


def test_reject_second_not_fresh_and_no_stats():
    (a, na), (b, nb) = split_restart(continuous())
    assert _code([(a, na), (_sub(b, ",round_start,0,1,", ",round_start,0,2,"), nb)]) == "merge_second_not_fresh"
    no_stats = "\n".join(l for l in b.splitlines() if ",player_stat," not in l) + "\n"
    assert _code([(a, na), (no_stats, nb)]) == "merge_second_no_stats"


def test_reject_time_overlap():
    (a, na), (b, nb) = split_restart(continuous())
    assert _code([(a, na), (b, "Log-2026-01-01-10-01-00.txt")]) == "merge_time_overlap"


def test_reject_team_mixed():
    """양쪽에 다 있는 선수들의 방향이 섞이면 거부(B1 만 안 뒤집힌 것처럼)."""
    (a, na), (b, nb) = split_restart(continuous(), flip=True)
    lines = [(l.replace(",1팀,B1,", ",2팀,B1,") if ",player_stat," in l else l) for l in b.splitlines()]
    assert _code([(a, na), ("\n".join(lines) + "\n", nb)]) == "merge_team_ambiguous"


def test_reject_attacker_mismatch():
    (a, na), (b, nb) = split_restart(continuous())
    lines = a.splitlines()
    i = max(k for k, l in enumerate(lines) if ",round_start," in l)
    lines[i] = lines[i].replace(",2,2팀,", ",2,1팀,")
    assert _code([("\n".join(lines) + "\n", na), (b, nb)]) == "merge_attacker_mismatch"


def test_roster_change_warns_and_merges():
    """D3: 교체 선수는 허용 + 경고. 팀 방향은 양쪽에 다 있는 선수로만 판정."""
    (a, na), (b, nb) = split_restart(continuous())
    b2 = b.replace(",B5,", ",B9,")
    merged, info = _merge([(a, na), (b2, nb)])
    w = info["warnings"]
    assert w and w[0]["code"] == "merge_roster_changed"
    assert w[0]["params"] == {"added": ["B9"], "removed": ["B5"]}
    # 새 선수는 슬롯 변환으로 팀이 붙는다(뒤집힘 보정 → 원래 2팀)
    assert any(",player_stat," in l and ",2팀,B9," in l for l in merged.splitlines())
