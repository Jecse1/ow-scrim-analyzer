# -*- coding: utf-8 -*-
"""재시작 병합 테스트용 가상 로그 — '끊기지 않은 로그'를 만들고, 워크숍 재시작이 하듯 여러 파일로 나눈다.

값은 전부 가상(선수 A1~A5·B1~B5, 날짜 2026-01-01). 실제 로그를 쓰지 않는다.
나누기(split_restart)는 실제 재시작 로그의 특징을 그대로 흉내 낸다:
  · 뒤 파일은 [hh:mm:ss]·게임 시각 0, 라운드 1, match_start 재기록, player_stat·점수는 그 파일 안에서 0 부터
  · 뒤 파일의 슬롯(1팀·2팀)이 바뀜(flip), 선수가 붙은 줄은 처음 pre_move 줄 동안 옛 슬롯으로 찍힘
  · 앞 파일 끝에 다음 라운드 준비 구간(round_start·hero_spawn)이 조금 남음
  · 파일 이름 = Log-YYYY-MM-DD-HH-MM-SS(실제 시계). 로그 시계는 라운드 전환 연출 동안 drift 초 멈춘다.
"""
from datetime import datetime, timedelta

MAP, MODE = "도라도", "호위"
T1 = [("A1", "라인하르트"), ("A2", "트레이서"), ("A3", "겐지"), ("A4", "아나"), ("A5", "루시우")]
T2 = [("B1", "윈스턴"), ("B2", "솔저: 76"), ("B3", "캐서디"), ("B4", "메르시"), ("B5", "키리코")]
BASE_TIME = datetime(2026, 1, 1, 10, 0, 0)
ROUND_GT = 200.0          # 라운드 하나의 게임 시간
SETUP_SEC = 40            # 준비 시간(로그 시계만 흐름)
GAP_SEC = 20              # 라운드 사이 로그 시계

_FLIP = {"1팀": "2팀", "2팀": "1팀"}
_NOT_SUMMED = {21, 28, 29, 30, 37}   # player_stat 상대 위치: 멀티킬 최고·비율
_ROUND_FIELD = {"round_start", "round_end", "setup_complete", "payload_progress", "objective_updated", "player_stat"}


def _ts(sec: int) -> str:
    return f"[{sec // 3600:02d}:{sec % 3600 // 60:02d}:{sec % 60:02d}]"


def _f(x: float) -> str:
    return str(int(round(x))) if abs(x - round(x)) < 1e-9 else f"{x:.2f}"


def _stat_values(r: int, pi: int, hero_share: float, gt_in_round: float) -> dict:
    """한 라운드에 쌓이는 증분(+6~+38, 비율 제외 개수형만). pi = 선수 번호(0~9)."""
    v = {k: 0.0 for k in range(6, 39)}
    v[6] = (pi % 5) + r          # 처치
    v[7] = (pi % 3) + 1          # 결정타
    v[8] = (pi + r) % 4          # 죽음
    v[9] = 1000.5 * r + 10 * pi
    v[11] = 800.25 * r + 5 * pi
    v[12] = 300 * (pi % 2)
    v[13] = 200.5
    v[15] = 900 + pi
    v[17] = pi % 2
    v[19] = 2
    v[20] = 2
    v[21] = 1 + (pi % 2) * r     # 멀티킬 최고(라운드 값)
    v[22] = 1
    v[27] = 10 + pi
    v[32] = 400 + 10 * pi
    v[33] = 200 + 5 * pi
    v[34] = 150 + pi
    v[35] = 4
    v[36] = 2
    v[38] = gt_in_round * hero_share
    return v


def continuous(rounds: int = 2, match_end: bool = False) -> str:
    """호위 맵 rounds 라운드짜리 '끊기지 않은' 로그. 2라운드에 A2 가 영웅을 바꾼다(키 2개)."""
    lines = [f"{_ts(0)} ,match_start,0,{MAP},{MODE},1팀,2팀"]
    cum = {}          # (팀, 선수, 영웅) → 누적 값 dict
    score = {"1팀": 0, "2팀": 0}
    ts, gt0 = 0, 0.0
    for r in range(1, rounds + 1):
        att = "1팀" if r % 2 else "2팀"
        lines.append(f"{_ts(ts)} ,round_start,{_f(gt0)},{r},{att},0,{0 if r == 1 else 3},0")
        for team, roster in (("1팀", T1), ("2팀", T2)):
            for name, hero in roster:
                lines.append(f"{_ts(ts + 5)} ,hero_spawn,{_f(gt0)},{team},{name},{hero},0,0")
        if r == 1:   # 준비 시간에만 고른 영웅(0초) — 실제 로그처럼 player_stat 에 0 으로 남는다
            lines.append(f"{_ts(ts + 8)} ,hero_swap,{_f(gt0)},2팀,B3,애쉬,캐서디,0")
        ts_setup = ts + SETUP_SEC
        lines.append(f"{_ts(ts_setup)} ,setup_complete,{_f(gt0)},{r},239.99")
        kills = [(20, "1팀", T1[r % 5], "2팀", T2[(r + 1) % 5]),
                 (45, "2팀", T2[r % 5], "1팀", T1[(r + 2) % 5]),
                 (90, "1팀", T1[(r + 3) % 5], "2팀", T2[(r + 3) % 5]),
                 (150, "2팀", T2[(r + 4) % 5], "1팀", T1[(r + 4) % 5])]
        for dt, kt, (kn, kh), vt, (vn, vh) in kills:
            lines.append(f"{_ts(ts_setup + dt)} ,****,{_f(gt0 + dt)},{kt},{kn},{kh},{vt},{vn},{vh},Primary Fire,10.0,0,0")
            lines.append(f"{_ts(ts_setup + dt)} ,damage,{_f(gt0 + dt)},{kt},{kn},{kh},{vt},{vn},{vh},Primary Fire,10.0,0,0,(1.00, 2.00, 3.00)")
        lines.append(f"{_ts(ts_setup + 60)} ,ultimate_start,{_f(gt0 + 60)},{att},{(T1 if att == '1팀' else T2)[0][0]},"
                     f"{(T1 if att == '1팀' else T2)[0][1]},0,1")
        lines.append(f"{_ts(ts_setup + 100)} ,payload_progress,{_f(gt0 + 100)},{r},{att},1,50.5")
        lines.append(f"{_ts(ts_setup + 120)} ,objective_updated,{_f(gt0 + 120)},{r},0,1")
        gt1 = gt0 + ROUND_GT
        ts_end = ts_setup + int(ROUND_GT)
        score[att] += 2 if r == 1 else 3
        lines.append(f"{_ts(ts_end)} ,round_end,{_f(gt1)},{r},{att},{score['1팀']},{score['2팀']},0,0,0")
        for pi, (team, name, hero) in enumerate([("1팀", n, h) for n, h in T1] + [("2팀", n, h) for n, h in T2]):
            plays = [(hero, 1.0)]
            if r >= 2 and name == "A2":
                plays = [(hero, 0.5), ("솜브라", 0.5)]
            for h, share in plays:
                inc = _stat_values(r, pi, share, ROUND_GT)
                key = (team, name, h)
                old = cum.get(key, {k: 0.0 for k in range(6, 39)})
                new = {k: old[k] + inc[k] for k in old}
                new[21] = max(old[21], inc[21])
                new[28] = new[27] / new[33] if new[33] else 0.0
                new[29] = new[36] / new[35] if new[35] else 0.0
                new[30] = 0.0
                new[37] = new[33] / (new[33] + new[34]) if (new[33] + new[34]) else 0.0
                cum[key] = new
        if r == 1:
            cum[("2팀", "B3", "애쉬")] = {k: 0.0 for k in range(6, 39)}
        for (team, name, hero), vals in cum.items():
            nums = ",".join(_f(vals[k]) for k in range(6, 39))
            lines.append(f"{_ts(ts_end)} ,player_stat,{_f(gt1)},{r},{team},{name},{hero},{nums}")
        ts, gt0 = ts_end + GAP_SEC, gt1
    if match_end:
        lines.append(f"{_ts(ts - GAP_SEC + 1)} ,match_end,{_f(gt0)},{rounds},{score['1팀']},{score['2팀']}")
    return "\n".join(lines) + "\n"


def _parts_of(line: str):
    return line.split(",")


def _event(line: str) -> str:
    p = line.split(",")
    return p[1].strip() if len(p) > 1 else ""


def _ts_of(line: str) -> int:
    h, m, s = line[1:9].split(":")
    return int(h) * 3600 + int(m) * 60 + int(s)


def split_restart(text: str, *, flip: bool = True, pre_move: int = 2, drift: int = 4, prep_tail: bool = True,
                  at_rounds=(2,)) -> list:
    """끊기지 않은 로그 → 재시작 파일들 [(텍스트, 파일 이름)]. at_rounds = 새 파일이 시작하는 라운드 번호들."""
    lines = text.splitlines()
    starts = {}
    for i, l in enumerate(lines):
        if _event(l) == "round_start":
            starts[int(l.split(",")[3])] = i
    bounds = [1] + list(at_rounds)
    idx = [0] + [starts[r] for r in at_rounds] + [len(lines)]
    out = []
    for p in range(len(bounds)):
        seg = lines[idx[p]:idx[p + 1]]
        if p == 0:
            part = list(seg)
            gap = 0
        else:
            first = seg[0].split(",")
            x0, g0, r0 = _ts_of(seg[0]), float(first[2]), bounds[p] - 1
            before = lines[:idx[p]]
            prev_scores = [l.split(",") for l in before if _event(l) == "round_end"][-1]
            s1p, s2p = float(prev_scores[5]), float(prev_scores[6])
            prev_stat = {}
            for l in before:
                if _event(l) == "player_stat":
                    q = l.split(",")
                    prev_stat[(q[4], q[5], q[6])] = q
            flipped = flip and (p % 2 == 1)
            part = [f"{_ts(0)} ,match_start,0,{MAP},{MODE},1팀,2팀"]
            moved = 0
            for j, l in enumerate(seg):
                q = l.split(",")
                ev = q[1].strip()
                q[0] = _ts(_ts_of(l) - x0) + " "
                try:
                    q[2] = _f(float(q[2]) - g0)
                except ValueError:
                    pass
                if ev in _ROUND_FIELD:
                    q[3] = str(int(q[3]) - r0)
                if j == 0:
                    q[5:] = ["0", "0", "0"]
                has_player = any(q[k] in _FLIP and k + 1 < len(q) and q[k + 1].strip()[:1] in "AB"
                                 and q[k + 1].strip()[1:].isdigit() for k in range(2, len(q)))
                keep_old = has_player and moved < pre_move
                if has_player:
                    moved += 1
                if ev == "round_end":
                    a, b = float(q[5]) - s1p, float(q[6]) - s2p
                    q[5], q[6] = (_f(b), _f(a)) if flipped else (_f(a), _f(b))
                if ev == "match_end":
                    a, b = float(q[-2]) - s1p, float(q[-1]) - s2p
                    q[-2], q[-1] = (_f(b), _f(a)) if flipped else (_f(a), _f(b))
                if ev == "player_stat":
                    prev = prev_stat.get((q[4], q[5], q[6]))
                    if prev is not None:
                        loc = [float(q[k]) - float(prev[k]) for k in range(7, 40)]
                        if all(abs(x) < 1e-9 for x in loc):
                            continue          # 이 파일 안에서 안 쓴 영웅은 찍히지 않는다
                        for k in range(7, 40):
                            if k - 1 not in _NOT_SUMMED:   # 최댓값·비율은 그 파일 안의 값 = 연속 값으로 둔다
                                q[k] = _f(float(q[k]) - float(prev[k]))
                if flipped and not keep_old:
                    q = [(_FLIP[x.strip()] if x.strip() in _FLIP else x) if k >= 2 else x for k, x in enumerate(q)]
                part.append(",".join(q))
            gap = x0 + drift * r0
        if p + 1 < len(bounds) and prep_tail:   # 끊긴 다음 라운드 준비 구간
            nxt = lines[idx[p + 1]]
            t_last = _ts_of(seg[-1])
            q = nxt.split(",")
            q[0] = _ts(t_last + 5 - (0 if p == 0 else _ts_of(seg[0]))) + " "
            fl = flip and (p % 2 == 1)
            if p > 0:
                q[2] = _f(float(q[2]) - float(seg[0].split(",")[2]))
                q[3] = str(int(q[3]) - (bounds[p] - 1))
                if fl:
                    q = [_FLIP.get(x.strip(), x) if k >= 2 else x for k, x in enumerate(q)]
            part.append(",".join(q))
            part.append(f"{q[0]},hero_spawn,{q[2]},{'2팀' if fl else '1팀'},A1,라인하르트,0,0")
        name = f"Log-{(BASE_TIME + timedelta(seconds=gap)).strftime('%Y-%m-%d-%H-%M-%S')}.txt"
        out.append(("\n".join(part) + "\n", name))
    return out
