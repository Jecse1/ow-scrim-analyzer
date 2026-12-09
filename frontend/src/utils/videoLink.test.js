import { describe, it, expect } from "vitest";
import { isSafeVideoUrl, buildVideoLink, segmentPauses, withTimeParam } from "./videoLink";

describe("isSafeVideoUrl", () => {
  it("http/https 절대 URL 만 허용", () => {
    for (const ok of ["https://youtu.be/abc?t=10", "https://www.youtube.com/watch?v=abc&t=5s", "http://example.com/v", "  https://youtu.be/x  "])
      expect(isSafeVideoUrl(ok)).toBe(true);
  });
  it("javascript:·data:·상대 주소·빈 값 거부", () => {
    for (const bad of ["javascript:alert(1)", " JavaScript:alert(1)", "java\tscript:alert(1)", "data:text/html,<b>x</b>",
                       "vbscript:x", "//youtu.be/abc", "youtu.be/abc", "", "   ", null, undefined, 123])
      expect(isSafeVideoUrl(bad)).toBe(false);
  });
});

// ── 재시작 병합 매치: 구간별 퍼즈 ─────────────────────────────────────────────
// 가상 매치: 영상에서 첫 로그 setup_complete = 1000초, 로그 시계 40초 → 첫 로그 [00:00:00] = 영상 960초.
// 둘째 로그는 첫 로그 시작 324초 뒤(파일 시각 차) 생성, 병합본에서 [hh:mm:ss] +320(= 324 − 전환 보정 4).
// 2라운드 자동 보정 4초(deltaSec). 이벤트 timestamp 는 파서 −2초 리드가 들어간 값.
const URL0 = "https://youtu.be/x";
const SEGS = [{ ts_from: 0, wall_from_sec: 0 }, { ts_from: 318, wall_from_sec: 324 }];
const base = (pauses, segs = SEGS) => ({ video_offset: 1000, game_setup_sec: 40, pauses, log_segments: segs });
const tOf = (url) => Number(new URL(url).searchParams.get("t"));
const P1 = { start_sec: 1030, end_sec: 1060 };   // 1부 퍼즈 30초
const P2 = { start_sec: 1340, end_sec: 1360 };   // 2부 퍼즈 20초
const EV1 = 100;   // 1부 이벤트 → 영상 1000 + (100 − 40) = 1060 (+1부 퍼즈)
const EV2 = 400;   // 2부 이벤트 → 영상 960 + 324 + (400 + 2 − 320) − 2 = 1364 (+2부 퍼즈만)

describe("buildVideoLink — 재시작 병합 매치 구간별 퍼즈", () => {
  it("1부 퍼즈는 1부 이벤트에만, 2부 퍼즈는 2부 이벤트에만 더한다", () => {
    const m = base([P1, P2]);
    expect(tOf(buildVideoLink(URL0, EV1, m, undefined, 0))).toBe(1060 + 30);
    expect(tOf(buildVideoLink(URL0, EV2, m, undefined, 4))).toBe(1364 + 20);
  });
  it("1부 퍼즈만 있으면 2부 이벤트는 그대로(파일 시각 차에 이미 들어 있음)", () => {
    expect(tOf(buildVideoLink(URL0, EV2, base([P1]), undefined, 4))).toBe(1364);
  });
  it("퍼즈 추가·수정·삭제", () => {
    const added = base([P1, P2, { start_sec: 1500, end_sec: 1510 }]);      // 2부 이벤트 뒤에 추가 → 영향 없음
    expect(tOf(buildVideoLink(URL0, EV2, added, undefined, 4))).toBe(1384);
    const longer = base([{ ...P1, end_sec: 1080 }, P2]);                     // 1부 퍼즈 50초로 수정
    expect(tOf(buildVideoLink(URL0, EV1, longer, undefined, 0))).toBe(1110);
    expect(tOf(buildVideoLink(URL0, EV2, longer, undefined, 4))).toBe(1384);
    const removed = base([P1]);                                             // 2부 퍼즈 삭제
    expect(tOf(buildVideoLink(URL0, EV2, removed, undefined, 4))).toBe(1364);
    const p2later = base([P1, { start_sec: 1350, end_sec: 1370 }]);          // 2부 퍼즈 시작을 10초 늦춤
    expect(tOf(buildVideoLink(URL0, EV2, p2later, undefined, 4))).toBe(1384);
  });
  it("구간 시작 직후(2부 round_start, timestamp = 318) 는 2부", () => {
    expect(segmentPauses([P1, P2], 318, base([P1, P2]))).toEqual([P2]);
    expect(segmentPauses([P1, P2], 317, base([P1, P2]))).toEqual([P1]);
  });
  it("옛 방식(game_setup_sec 없음)도 같은 규칙 — 첫 로그 시작 = video_offset", () => {
    const m = { video_offset: 960, game_setup_sec: null, pauses: [P1, P2], log_segments: SEGS };
    expect(tOf(buildVideoLink(URL0, EV2, m, undefined, 4))).toBe(960 + 4 + 400 + 20);
  });
  it("병합하지 않은 매치(log_segments 없음·1개)는 예전과 같다", () => {
    for (const segs of [undefined, null, [{ ts_from: 0, wall_from_sec: 0 }]]) {
      const m = { video_offset: 1000, game_setup_sec: 40, pauses: [P1, P2], log_segments: segs };
      expect(segmentPauses(m.pauses, EV2, m)).toBe(m.pauses);
      expect(tOf(buildVideoLink(URL0, EV2, m, undefined, 4))).toBe(1364 + 30 + 20);
    }
  });
});

describe("buildVideoLink — 원래 주소의 t 파라미터 위치", () => {
  const m = { video_offset: 100 };
  it("맨 앞 ?t= 를 지워도 나머지 쿼리가 ? 로 이어진다", () => {
    expect(buildVideoLink("https://youtu.be/ABC?t=30&si=xyz", 20, m)).toBe("https://youtu.be/ABC?si=xyz&t=120");
    expect(buildVideoLink("https://www.youtube.com/watch?t=30&v=ABC", 20, m)).toBe("https://www.youtube.com/watch?v=ABC&t=120");
  });
  it("#t= 조각은 지우고 쿼리에 t 를 단다", () => {
    expect(buildVideoLink("https://youtu.be/ABC#t=30", 20, m)).toBe("https://youtu.be/ABC?t=120");
  });
  it("기존 동작: 뒤쪽 &t=·t 없는 주소", () => {
    expect(buildVideoLink("https://www.youtube.com/watch?v=ABC&t=5s", 20, m)).toBe("https://www.youtube.com/watch?v=ABC&t=120");
    expect(buildVideoLink("https://youtu.be/ABC", 20, m)).toBe("https://youtu.be/ABC?t=120");
  });
});

describe("withTimeParam — 수기 매치 영상 버튼(t=video_start_sec)", () => {
  it("?t= 만 있던 주소도 ? 로 시작한다", () => {
    expect(withTimeParam("https://youtu.be/ABC?t=30", 120)).toBe("https://youtu.be/ABC?t=120");
    expect(withTimeParam("https://www.youtube.com/live/ABC?t=10", 5)).toBe("https://www.youtube.com/live/ABC?t=5");
    expect(withTimeParam("https://www.youtube.com/watch?v=ABC", 7)).toBe("https://www.youtube.com/watch?v=ABC&t=7");
  });
});
