# -*- coding: utf-8 -*-
"""파서 헬퍼 고정값."""
import pytest

from parsers.log_parser import (
    time_str_to_seconds, parse_log_timestamp, normalize_team_name, get_role_score,
    get_player_role_score,
)


@pytest.mark.parametrize("s, expected", [
    ("00:00:00", 0), ("00:05:48", 348), ("01:02:03", 3723), ("5:07", 307), ("42", 42),
    ("00.01.02", 62), ("00-01-02", 62), ("", 0), (None, 0), ("ab:cd", 0), ("1:2:3:4", 0),
])
def test_time_str_to_seconds(s, expected):
    assert time_str_to_seconds(s) == expected


@pytest.mark.parametrize("line, expected", [
    ("[00:05:48] ,player_stat,185.23", 348),
    ("[00:00:00] ,match_start,0", 0),
    ("player_stat,185.23", 0.0),        # '[' 로 시작하지 않으면 0
    ("[xx:yy:zz] ,kill", 0),            # 형식 불일치도 0 (조용한 대체 — precheck 가 경고)
])
def test_parse_log_timestamp(line, expected):
    assert parse_log_timestamp(line) == expected


def test_normalize_team_name():
    assert normalize_team_name("  Team A ") == "team a"
    assert normalize_team_name(None) == ""
    assert normalize_team_name("1팀") == "1팀"


def test_get_role_score():
    assert get_role_score("라인하르트") == 0
    assert get_role_score("아나") == 2
    assert get_role_score("트레이서") == 1
    assert get_role_score("없는영웅") == 1


def test_get_player_role_score_uses_hero_only():
    # 선수명 기반 역할 예외는 없다 — 영웅명과 같은 닉네임이어도 대표 영웅 역할로만 판정.
    assert get_player_role_score("우양", "트레이서") == 1
    assert get_player_role_score("벤데타", "아나") == 2
    assert get_player_role_score("PlayerA", "우양") == get_role_score("우양")


@pytest.mark.parametrize("tail, expected", [
    ("700,2,2,0", ("Team A 승 (2 : 0)", 2, 0)),   # 정상 줄 = 경기 시간·라운드·점수 2칸
    ("700,2,2", ("Team A 승 (2 : 0)", 2, 0)),     # 점수 칸이 잘린 줄 — 라운드 점수(2:0)를 쓴다
    ("700,2", ("Team A 승 (2 : 0)", 2, 0)),       # 경기 시간이 점수로 들어가면 안 된다
    ("700,2,2,", ("Team A 승 (2 : 0)", 2, 0)),    # 쉼표 뒤에서 끊긴 줄 — 칸은 4개지만 숫자는 3개
    ("700,2,nan,1", ("Team A 승 (2 : 0)", 2, 0)), # 점수 칸이 숫자가 아님 — 라운드·점수를 섞어 읽지 않는다
])
def test_truncated_match_end_does_not_supply_score(fixture_text, tail, expected):
    from parsers.log_parser import parse_overwatch_log
    from services.stats import calculate_pure_stats
    text = fixture_text("control_simple.txt").replace(",match_end,700,2,2,0", f",match_end,{tail}")
    target = {}
    calculate_pure_stats(parse_overwatch_log(text, custom_t1="Team A", custom_t2="Team Z"), target)
    assert (target["result"], target["score_t1"], target["score_t2"]) == expected
