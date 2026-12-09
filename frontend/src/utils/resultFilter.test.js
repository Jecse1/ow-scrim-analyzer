import { describe, it, expect } from "vitest";
import { matchesResultTag } from "./resultFilter";

describe("matchesResultTag — 종합 통계 결과 태그", () => {
  const BASE = "Team A";
  const lossToMu = { winner: "무지개", result: "무지개 승 (1 : 2)" };
  const draw = { winner: "Draw", result: "무승부 (1 : 1)" };
  const win = { winner: BASE, result: "Team A 승 (2 : 1)" };
  it("팀명에 '무' 가 든 상대에게 진 매치는 패배, 무승부 아님", () => {
    expect(matchesResultTag(lossToMu, "draw", BASE)).toBe(false);
    expect(matchesResultTag(lossToMu, "loss", BASE)).toBe(true);
    expect(matchesResultTag(lossToMu, "win", BASE)).toBe(false);
  });
  it("무승부·승리", () => {
    expect(matchesResultTag(draw, "draw", BASE)).toBe(true);
    expect(matchesResultTag(draw, "loss", BASE)).toBe(false);
    expect(matchesResultTag(win, "win", BASE)).toBe(true);
    expect(matchesResultTag(win, "loss", "All")).toBe(true);
  });
});
