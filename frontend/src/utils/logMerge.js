// 재시작으로 갈린 로그 병합(서버 parsers/log_merge) — 화면 문구 도우미. 업로드·명단 응답의 merge 요약과
// 병합 불가(422 detail = { code, params })를 i18n 문구로 바꾼다. 서버 코드는 화면에 그대로 노출하지 않는다.

export const MAX_LOG_FILES = 2;

const ERR_KEYS = {
  merge_too_few: "lmErrTooFew",
  merge_too_many: "lmErrTooMany",
  merge_no_file_time: "lmErrNoFileTime",
  merge_same_file: "lmErrSameFile",
  merge_mode_unsupported: "lmErrMode",
  merge_map_mismatch: "lmErrMap",
  merge_order: "lmErrOrder",
  merge_first_has_match_end: "lmErrFirstMatchEnd",
  merge_first_no_round_end: "lmErrFirstNoRoundEnd",
  merge_first_round_played: "lmErrFirstPlayed",
  merge_second_not_fresh: "lmErrSecondNotFresh",
  merge_second_no_stats: "lmErrSecondNoStats",
  merge_time_overlap: "lmErrOverlap",
  merge_team_ambiguous: "lmErrTeam",
  merge_attacker_mismatch: "lmErrAttacker",
};

const fill = (tpl, params = {}) =>
  String(tpl || "").replace(/\{(\w+)\}/g, (_, k) => {
    const v = params[k];
    return Array.isArray(v) ? v.join(", ") : v == null ? "" : String(v);
  });

export function isMergeError(detail) {
  return !!detail && typeof detail === "object" && typeof detail.code === "string" && detail.code.startsWith("merge_");
}

// 같은 코드라도 사유(params.reason)가 다른 문구가 필요한 경우
const ERR_REASON_KEYS = {
  merge_team_ambiguous: { no_common_players: "lmErrTeamNoCommon" },
};

export function mergeErrorText(detail, t) {
  const key = ERR_REASON_KEYS[detail?.code]?.[detail?.params?.reason] || ERR_KEYS[detail?.code];
  return `${t.lmErrPrefix}: ${key ? fill(t[key], detail.params) : fill(t.lmErrUnknown, { code: detail?.code })}`;
}

// 서버가 고정 문자열로 보내는 실패 사유 → i18n 키(routers/scrims.py RENUMBER_*)
const DETAIL_KEYS = {
  "log renumber failed": "sdRenumberFail",
  "log renumber rollback failed": "sdRenumberRollbackFail",
};

// axios 오류의 detail → 사람이 읽을 문구(병합 오류면 i18n, 문자열이면 그대로, 그 밖은 JSON).
export function errorDetailText(err, t) {
  const d = err?.response?.data?.detail;
  if (isMergeError(d)) return mergeErrorText(d, t);
  if (typeof d === "string" && DETAIL_KEYS[d] && t[DETAIL_KEYS[d]]) return t[DETAIL_KEYS[d]];
  if (typeof d === "string") return d;
  return d ? JSON.stringify(d) : err?.message || "";
}

// 파일 선택 1~2개 → [file, file2|null]. 3개 이상이면 null(호출부가 lmErrTooMany 를 알린다).
export function pickLogFiles(fileList) {
  const files = Array.from(fileList || []).filter(Boolean);
  if (files.length > MAX_LOG_FILES) return null;
  return [files[0] || null, files[1] || null];
}

const mmss = (sec) => {
  const s = Math.max(0, Math.round(Number(sec) || 0));
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), r = s % 60;
  return h ? `${h}:${String(m).padStart(2, "0")}:${String(r).padStart(2, "0")}` : `${m}:${String(r).padStart(2, "0")}`;
};

// merge 요약(업로드·명단 응답, 매치 응답 log_merge) → 한 줄 설명 + 경고 줄들
export function mergeSummaryLines(merge, t) {
  if (!merge) return [];
  const flips = merge.labels_flipped || [];
  const lines = [fill(t.lmSummaryTpl, {
    n: merge.parts,
    shift: (merge.wall_shift_sec || []).map(mmss).join(", "),
    flip: flips.some(Boolean) ? t.lmFlipYes : t.lmFlipNo,
  })];
  if (merge.reordered) lines.push(t.lmReordered);
  for (const w of merge.warnings || []) {
    if (w.code === "merge_roster_changed") {
      lines.push(fill(t.lmWarnRoster, { added: (w.params?.added || []).join(", ") || "-", removed: (w.params?.removed || []).join(", ") || "-" }));
    }
  }
  return lines;
}

// 매치 상세 칩의 마우스 올림 설명
export function mergeBadgeTitle(merge, t) {
  if (!merge) return "";
  return fill(t.lmBadgeTitle, {
    n: merge.parts,
    gap: (merge.segments || []).slice(1).map((s) => s.wall_from_sec).join(", "),
    drift: merge.drift_sec,
    names: (merge.names || []).join(" + "),
  });
}

export function mergeBadgeText(merge, t) {
  return merge ? fill(t.lmBadge, { n: merge.parts }) : "";
}
