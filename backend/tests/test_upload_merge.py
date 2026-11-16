# -*- coding: utf-8 -*-
"""재시작 로그 병합 — 업로드(file2)·명단·rebuild·삭제·재업로드 경로(전용 임시 DB, test_session_lifecycle 와 같은 방식).

가상 로그(restart_logs)만 쓴다. 끊기지 않은 로그를 올린 매치와 나눈 로그 2개를 올린 매치가 같은 결과인지 본다.
"""
import os

from restart_logs import continuous, split_restart
from test_session_lifecycle import iso, _register, _seg, _read, _meta_match, _snap, _rebuild, _wait_rebuild  # noqa: F401

BASE, OPP = "Team A", "Team Z"


def _seg_escort(**kw):
    return _seg(t1=BASE, t2=OPP, map_name="도라도", **kw)


def _up(c, sid, idx, parts, **data):
    files = {"file": (parts[0][1], parts[0][0].encode("utf-8"), "text/plain")}
    if len(parts) > 1:
        files["file2"] = (parts[1][1], parts[1][0].encode("utf-8"), "text/plain")
    return c.post("/api/matches/upload", data={"scrim_id": sid, "match_index": str(idx), **data}, files=files)


def _rows_files(rows, sid):
    return sorted(n for n in os.listdir(rows) if n.startswith(f"{sid}_"))


def _strip(snap):
    return {k: v for k, v in snap.items() if k not in ("match_index",)}


def test_upload_two_logs_equals_continuous(iso):
    c, rows, _ = iso
    cont = continuous()
    parts = split_restart(cont)
    sid, mids = _register(c, "merge-eq", [_seg_escort(), _seg_escort()], date="2026-01-01", hours=("10", "11"))
    r1 = _up(c, sid, 1, [(cont, "Log-2026-01-01-10-00-00.txt")])
    assert r1.status_code == 200 and "merge" not in r1.json()
    r2 = _up(c, sid, 2, list(reversed(parts)))   # 고른 순서는 상관없음
    assert r2.status_code == 200, r2.text
    m = r2.json()["merge"]
    assert m["parts"] == 2 and m["reordered"] is True and m["labels_flipped"] == [True]
    assert _strip(_snap(c, mids[2])) == _strip(_snap(c, mids[1]))
    # 원본 2개(업로드 바이트 그대로) + 병합본
    assert _rows_files(rows, sid) == sorted([f"{sid}_1.txt", f"{sid}_2.txt", f"{sid}_2.part1.txt",
                                             f"{sid}_2.part2.txt", f"{sid}_meta.json"])
    with open(f"{rows}/{sid}_2.part1.txt", "rb") as f:
        assert f.read() == parts[0][0].encode("utf-8")
    with open(f"{rows}/{sid}_2.part2.txt", "rb") as f:
        assert f.read() == parts[1][0].encode("utf-8")
    rec = _meta_match(rows, sid, mids[2])["log_merge"]
    assert rec["files"] == [f"{sid}_2.part1.txt", f"{sid}_2.part2.txt"]
    assert [p["name"] for p in rec["parts"]] == [parts[0][1], parts[1][1]]
    # 매치 응답: 병합 매치만 log_merge·log_segments
    d2, d1 = c.get(f"/api/matches/{mids[2]}").json(), c.get(f"/api/matches/{mids[1]}").json()
    assert d2["log_merge"]["parts"] == 2 and len(d2["log_segments"]) == 2
    assert "log_merge" not in d1 and "log_segments" not in d1
    # 이벤트 timestamp 도 끊기지 않은 로그와 같다(영상 링크 입력)
    ev = lambda d: [(e["event_type"], e["timestamp"]) for r in d["rounds"] for e in r.get("events") or []]
    assert ev(d2) == ev(d1)


def test_dry_run_and_reject_write_nothing(iso):
    c, rows, _ = iso
    parts = split_restart(continuous())
    sid, mids = _register(c, "merge-dry", [_seg_escort()], date="2026-01-02", hours=("10", "11"))
    before = _rows_files(rows, sid)
    r = _up(c, sid, 1, parts, dry_run="1")
    assert r.status_code == 200 and r.json()["status"] == "dry_run" and r.json()["merge"]["parts"] == 2
    assert _rows_files(rows, sid) == before
    bad = _up(c, sid, 1, [parts[0], (parts[1][0], "renamed.txt")])
    assert bad.status_code == 422
    assert bad.json()["detail"]["code"] == "merge_no_file_time"
    assert bad.json()["detail"]["params"] == {"names": ["renamed.txt"]}
    assert _rows_files(rows, sid) == before
    assert c.get(f"/api/matches/{mids[1]}").json()["rounds"] == []


def test_roster_with_file2(iso):
    c, _rows, _ = iso
    parts = split_restart(continuous())
    files = {"file": (parts[0][1], parts[0][0].encode(), "text/plain")}
    one = c.post("/api/logs/roster", files=files)
    assert one.status_code == 200 and "merge" not in one.json()
    two = c.post("/api/logs/roster", files={**files, "file2": (parts[1][1], parts[1][0].encode(), "text/plain")})
    assert two.status_code == 200 and two.json()["merge"]["parts"] == 2
    team1 = {p["name"] for p in two.json()["teams"][0]["players"]}
    assert team1 == {"A1", "A2", "A3", "A4", "A5"}
    bad = c.post("/api/logs/roster", files={**files, "file2": (parts[0][1], parts[0][0].encode(), "text/plain")})
    assert bad.status_code == 422 and bad.json()["detail"]["code"] == "merge_same_file"


def test_rebuild_reproduces_and_rewrites(iso):
    c, rows, scrims = iso
    parts = split_restart(continuous())
    sid, mids = _register(c, "merge-rb", [_seg_escort()], date="2026-01-03", hours=("10", "11"))
    assert _up(c, sid, 1, parts).status_code == 200
    assert c.patch(f"/api/matches/{mids[1]}", json={"swapTeams": True}).status_code == 200   # 자리 바꾸기도 함께
    live = _snap(c, mids[1])
    merged_text = _read(f"{rows}/{sid}_1.txt")
    _rebuild(c)
    st = c.get("/api/admin/rebuild-db/status").json()
    assert _snap(c, mids[1]) == live and st["merge_rewritten"] == []
    assert c.get(f"/api/matches/{mids[1]}").json()["log_merge"]["parts"] == 2

    # 저장된 병합본이 다시 병합한 결과와 다르면(규칙 변경) → 새 결과를 쓰고 파일을 바꾼 뒤 보고
    with open(f"{rows}/{sid}_1.txt", "w", encoding="utf-8") as f:
        f.write(merged_text.replace(",damage,", ",damage,", 1) + "[99:00:00] ,junk\n")
    _rebuild(c)
    st = c.get("/api/admin/rebuild-db/status").json()
    assert st["merge_rewritten"] == [f"{sid} #1"]
    assert _read(f"{rows}/{sid}_1.txt") == merged_text and _snap(c, mids[1]) == live

    # 원본이 바뀌었으면 저장된 병합본으로 재구축 + parse_errors
    with open(f"{rows}/{sid}_1.part2.txt", "rb") as f:
        orig = f.read()
    with open(f"{rows}/{sid}_1.part2.txt", "ab") as f:
        f.write(b"[00:00:01] ,junk\n")
    assert c.post("/api/admin/rebuild-db").status_code == 202
    st = _wait_rebuild(c)
    assert st["state"] == "done"
    assert st["parse_errors"] == [f"{sid}_1.txt: merge source changed ({sid}_1.part2.txt)"]
    assert _snap(c, mids[1]) == live
    with open(f"{rows}/{sid}_1.part2.txt", "wb") as f:   # 다음 rebuild(다른 테스트)에 영향 없게 되돌림
        f.write(orig)


def test_single_reupload_clears_merge_and_delete_removes_parts(iso):
    c, rows, _ = iso
    cont = continuous()
    parts = split_restart(cont)
    sid, mids = _register(c, "merge-del", [_seg_escort(), _seg_escort()], date="2026-01-04", hours=("10", "11"))
    assert _up(c, sid, 1, parts).status_code == 200
    assert _up(c, sid, 2, parts).status_code == 200
    # 1개 로그로 교체 → 원본 파일·기록 제거
    assert _up(c, sid, 1, [(cont, "Log-2026-01-04-10-00-00.txt")]).status_code == 200
    assert not os.path.exists(f"{rows}/{sid}_1.part1.txt") and not os.path.exists(f"{rows}/{sid}_1.part2.txt")
    assert _meta_match(rows, sid, mids[1])["log_merge"] is None
    assert "log_merge" not in c.get(f"/api/matches/{mids[1]}").json()
    # 매치 삭제 → 그 매치 원본도 삭제
    assert c.delete(f"/api/matches/{mids[2]}").status_code == 200
    assert not any(n.startswith(f"{sid}_2") for n in os.listdir(rows))
    # 세션 삭제 → 남은 파일 전부
    assert _up(c, sid, 1, parts).status_code == 200
    assert c.delete(f"/api/sessions/{sid}").status_code == 200
    assert _rows_files(rows, sid) == []
