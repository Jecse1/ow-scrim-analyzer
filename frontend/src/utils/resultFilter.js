// 종합 통계 결과 태그(승·패·무) 필터. 무승부 = 유효 승자(winner, 수기 보정 반영)가 'Draw'.
// result 문자열에 '무' 가 들어 있는지로 보면 팀명에 '무' 가 든 팀의 승리('무지개 승 (1 : 2)')까지 무승부로 잡혔다.
export function matchesResultTag(m, value, baseTeam) {
  const isDraw = m.winner === 'Draw';
  if (value === 'draw') return isDraw;
  if (baseTeam === 'All') return true;
  const isWin = m.winner === baseTeam;
  if (value === 'win') return isWin;
  if (value === 'loss') return !isWin && !isDraw;
  return true;
}
