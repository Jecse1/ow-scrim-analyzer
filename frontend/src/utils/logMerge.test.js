import { describe, it, expect } from "vitest";
import { isMergeError, mergeErrorText, errorDetailText, pickLogFiles, mergeSummaryLines, mergeBadgeTitle, mergeBadgeText } from "./logMerge";
import { uploadFailReason, formatFailReason } from "./registerFlow";
import { precheckLine } from "./precheckText";
import ko from "../i18n/ko";

const MERGE = { parts: 2, names: ["Log-2026-01-01-10-00-00.txt", "Log-2026-01-01-10-05-24.txt"], reordered: true,
  drift_sec: 4, wall_shift_sec: [320], labels_flipped: [true],
  segments: [{ log_from_sec: 0, wall_from_sec: 0 }, { log_from_sec: 320, wall_from_sec: 324 }],
  warnings: [{ code: "merge_roster_changed", params: { added: ["B9"], removed: [] } }] };

describe("errorDetailText — 순번 변경 실패(서버 고정 문자열)", () => {
  const err = (detail) => ({ response: { data: { detail } } });
  it("번호 이동 실패·되돌리기 실패는 i18n 안내, 다른 문자열은 그대로", () => {
    expect(errorDetailText(err("log renumber failed"), ko)).toBe(ko.sdRenumberFail);
    expect(errorDetailText(err("log renumber rollback failed"), ko)).toBe(ko.sdRenumberRollbackFail);
    expect(ko.sdRenumberFail && ko.sdRenumberRollbackFail).toBeTruthy();
    expect(errorDetailText(err("DB error"), ko)).toBe("DB error");
  });
});

describe("logMerge 문구 — 팀 대응 실패 사유", () => {
  it("공통 선수가 없으면 '팀 방향이 엇갈림' 이 아니라 공통 선수 없음 문구", () => {
    const none = mergeErrorText({ code: "merge_team_ambiguous", params: { reason: "no_common_players" } }, ko);
    const mixed = mergeErrorText({ code: "merge_team_ambiguous", params: { reason: "mixed" } }, ko);
    expect(none).toContain(ko.lmErrTeamNoCommon);
    expect(mixed).toContain(ko.lmErrTeam);
    expect(ko.lmErrTeamNoCommon).toBeTruthy();
    expect(none).not.toBe(mixed);
  });
});

describe("logMerge 문구", () => {
  it("병합 불가 detail → i18n 문구(배열 값은 쉼표로)", () => {
    const d = { code: "merge_no_file_time", params: { names: ["a.txt", "b.txt"] } };
    expect(isMergeError(d)).toBe(true);
    expect(isMergeError("text")).toBe(false);
    expect(mergeErrorText(d, ko)).toContain("a.txt, b.txt");
    expect(mergeErrorText({ code: "merge_new_thing", params: {} }, ko)).toContain("merge_new_thing");
  });
  it("axios 오류 detail: 병합 오류·문자열·그 밖", () => {
    expect(errorDetailText({ response: { data: { detail: { code: "merge_same_file", params: {} } } } }, ko)).toBe(`${ko.lmErrPrefix}: ${ko.lmErrSameFile}`);
    expect(errorDetailText({ response: { data: { detail: "Match not found" } } }, ko)).toBe("Match not found");
    expect(errorDetailText({ message: "Network Error" }, ko)).toBe("Network Error");
  });
  it("업로드 실패 사유 — 병합 오류는 사유 문구", () => {
    const r = uploadFailReason({ response: { status: 422, data: { detail: { code: "merge_map_mismatch", params: { map1: "x", map2: "y" } } } } });
    expect(r.code).toBe("merge");
    expect(formatFailReason(r, ko)).toContain("x / y");
  });
  it("파일 1~2개만", () => {
    const f = (n) => new File(["x"], n);
    expect(pickLogFiles([f("a")])[1]).toBe(null);
    expect(pickLogFiles([f("a"), f("b")]).map((x) => x.name)).toEqual(["a", "b"]);
    expect(pickLogFiles([f("a"), f("b"), f("c")])).toBe(null);
  });
  it("요약·칩·업로드 결과 줄", () => {
    const lines = mergeSummaryLines(MERGE, ko);
    expect(lines[0]).toContain("+5:20");
    expect(lines).toContain(ko.lmReordered);
    expect(lines.some((l) => l.includes("B9"))).toBe(true);
    expect(mergeBadgeText(MERGE, ko)).toBe("로그 2개 병합");
    expect(mergeBadgeTitle(MERGE, ko)).toContain("324");
    expect(precheckLine({ merge: MERGE }, ko)).toContain("+5:20");
    expect(mergeSummaryLines(null, ko)).toEqual([]);
    expect(precheckLine({}, ko)).toBe("");
  });
});
