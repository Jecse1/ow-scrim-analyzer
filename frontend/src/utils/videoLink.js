/**
 * 장면 −2초 리드는 파서(events.timestamp)에 이미 반영됨. 여기서 추가 보정 금지.
 *
 * YouTube 링크에 이벤트 시점 t= 파라미터를 추가해 반환.
 *
 * 신 방식 (game_setup_sec != null):
 *   video_offset = 영상에서 setup_complete 시점 (초)
 *   youtube_t = video_offset + (event.timestamp - game_setup_sec)
 *
 * 옛날 방식 (game_setup_sec == null, 기존 매치 호환):
 *   video_offset = 영상에서 match_start 시점 (초)
 *   youtube_t = video_offset + event.timestamp
 */
// 새 탭으로 열어도 되는 영상 주소: http/https 절대 URL 만(javascript:·data: 등 거부). 서버 schemas.check_video_url 과 같은 규칙.
// URL 파서는 스킴 안의 탭·개행을 지우고 해석하므로 그 결과의 protocol 로 판단한다.
export function isSafeVideoUrl(url) {
  if (typeof url !== 'string') return false;
  const s = url.trim();
  if (!s) return false;
  try {
    const u = new URL(s);
    return (u.protocol === 'http:' || u.protocol === 'https:') && !!u.host;
  } catch {
    return false;
  }
}

export function hasVideo(videoUrl) {
  return !!(videoUrl && videoUrl.trim() !== '');
}

// 재시작으로 갈린 로그를 이어 붙인 매치(match.log_segments, 서버 parsers/log_merge.link_segments):
// 이벤트가 속한 로그 구간 안에서 시작한 퍼즈만 더한다. 뒤 구간 위치는 파일 시각 차(실제 시계)로 잡혀
// 앞 구간 퍼즈 시간이 이미 들어 있으므로, 앞 구간 퍼즈를 뒤 구간 이벤트에 또 더하면 이중 계산이 된다.
//   구간 k = ts_from ≤ eventTimestamp 인 마지막 구간(ts_from 은 이벤트 timestamp 와 같은 좌표)
//   구간 k 의 영상 범위 = [첫 로그 시작 + wall_from_sec(k), 첫 로그 시작 + wall_from_sec(k+1)), 첫 구간 왼쪽은 열림
//   첫 로그 시작의 영상 위치 = video_offset − game_setup_sec(옛 방식은 video_offset)
// log_segments 가 없으면(로그 1개 매치) pauses 를 그대로 돌려준다 — 기존 링크와 같다.
export function segmentPauses(pauses, eventTimestamp, match) {
  const segs = match?.log_segments;
  if (!Array.isArray(segs) || segs.length < 2) return pauses;
  let k = 0;
  for (let i = 1; i < segs.length; i++) if (eventTimestamp >= segs[i].ts_from) k = i;
  const logStart = (Number(match?.video_offset) || 0) - (match?.game_setup_sec ?? 0);
  const lo = k === 0 ? -Infinity : logStart + segs[k].wall_from_sec;
  const hi = k + 1 < segs.length ? logStart + segs[k + 1].wall_from_sec : Infinity;
  return pauses.filter((p) => p.start_sec >= lo && p.start_sec < hi);
}

export function buildVideoLink(videoUrl, eventTimestamp, match, pauseOverride, deltaSec = 0) {
  if (!videoUrl) return null;

  const videoOffset = Number(match?.video_offset) ?? 0;
  const gameSetupSec = match?.game_setup_sec;
  const pauses = segmentPauses(pauseOverride ?? match?.pauses ?? [], eventTimestamp, match);
  // deltaSec = 라운드 전환 연출 동안 경기 타이머가 멈춰 생기는 영상 축 지연(라운드별 보정값).
  // pause와 같은 성질(영상에만 존재하는 시간)이므로 pause 포함 판정 전에 base에 더한다.
  const delta = Number(deltaSec) || 0;

  let targetVideoTime;
  if (gameSetupSec != null) {
    targetVideoTime = videoOffset + delta + (eventTimestamp - gameSetupSec);
  } else {
    targetVideoTime = videoOffset + delta + eventTimestamp;
  }

  if (pauses.length > 0) {
    const sorted = [...pauses].sort((a, b) => a.start_sec - b.start_sec);
    for (const p of sorted) {
      if (p.start_sec <= targetVideoTime) targetVideoTime += (p.end_sec - p.start_sec);
    }
  }

  const finalTime = Math.max(0, Math.floor(targetVideoTime));

  return withTimeParam(videoUrl, finalTime);
}

/**
 * 영상 주소의 기존 시작 시각(쿼리 t=·조각 #t=)을 지우고 ?t=/&t= 로 sec 를 단다.
 * 맨 앞 ?t= 를 지운 뒤 남은 쿼리를 ? 로 잇는다(예전: '…/ABC&si=x?t=…' 처럼 주소가 깨졌다).
 */
export function withTimeParam(videoUrl, sec) {
  const hashAt = videoUrl.indexOf('#');
  const hash = hashAt >= 0 ? videoUrl.slice(hashAt) : '';
  const noHash = hashAt >= 0 ? videoUrl.slice(0, hashAt) : videoUrl;
  const qAt = noHash.indexOf('?');
  const path = qAt >= 0 ? noHash.slice(0, qAt) : noHash;
  const params = qAt >= 0 ? noHash.slice(qAt + 1).split('&').filter(p => p && !/^t=/.test(p)) : [];
  params.push(`t=${sec}`);
  const keptHash = /^#t=/.test(hash) ? '' : hash;
  return `${path}?${params.join('&')}${keptHash}`;
}
