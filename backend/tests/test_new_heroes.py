# -*- coding: utf-8 -*-
"""신규 영웅 정본 반영 확인 — 허드슨(2026-12-08 패치)·독트린 영문명 보강.

로그 표기("허드슨")와 스킬 칸 매핑은 실제 로그 없이 넣은 값이라, 첫 로그가 들어오면 다시 확인한다.
"""
from banpick.data import hero_role
from config import HERO_ROLE_DATA, KOREAN_HERO_MAP
from game_data import BANPICK_HEROES, HEROES_DATA
from log_normalizer import HERO_EN2KO, normalize_text
from services import ability_query as aq


def test_hudson_role_and_banpick():
    assert HERO_ROLE_DATA["허드슨"] == "damage"
    assert HERO_ROLE_DATA["Hudson"] == "damage"
    assert hero_role("hudson") == "Damage"
    damage = [h["id"] for h in BANPICK_HEROES if h["role"] == "Damage"]
    assert damage[-1] == "hudson"


def test_banpick_order_unique():
    orders = [h["banpick"]["order"] for h in HEROES_DATA if h.get("banpick")]
    assert len(orders) == len(set(orders))


def test_hudson_skill_names_and_resolve():
    assert aq.resolve_hero("Hudson") == "허드슨"
    assert aq.skill_names("허드슨") == {
        "1": {"ko": "고공 이동", "en": "High Line", "zh": "High Line"},
        "2": {"ko": "주먹다짐", "en": "Roughhouse", "zh": "Roughhouse"},
    }
    for name, key in [("고공 이동", "Ability 1"), ("Roughhouse", "Ability 2"), ("소등", "Ultimate"),
                      ("Lights Out", "Ultimate"), ("전천후 우산", "Secondary Fire"), ("Weatherproof", "Secondary Fire")]:
        assert aq.resolve_skill(name) == [("허드슨", key)], name


def test_english_log_names_map_to_korean():
    # Hudson 은 koreanHeroMap 역파생으로, Doctrine 은 heroEn2koExplicit 로 한글 정본이 된다.
    assert KOREAN_HERO_MAP["허드슨"] == "Hudson"
    assert HERO_EN2KO["Hudson"] == "허드슨"
    assert HERO_EN2KO["Doctrine"] == "독트린"
    out, res = normalize_text("[00:01:00] ,ability_1_used,60.0,Team 1,P1,Hudson,0\n"
                              "[00:01:01] ,ability_2_used,61.0,Team 2,P2,Doctrine,0\n")
    rows = [line.split(",") for line in out.splitlines()]
    assert rows[0][3:6] == ["1팀", "P1", "허드슨"]
    assert rows[1][3:6] == ["2팀", "P2", "독트린"]
    assert not res.warnings


def test_english_log_accented_hero_names_map_to_korean():
    # 영어 로그 실제 표기의 액센트(Lúcio·Torbjörn)도 한글 정본으로 바꾼다 — 역파생은 액센트 없는 영문만 준다
    out, res = normalize_text("[00:01:00] ,kill,60.0,Team 1,P1,Torbjörn,Team 2,P2,Lúcio,0,0,0\n")
    assert out.split(",")[5] == "토르비욘" and out.split(",")[8] == "루시우"
    assert not res.warnings
