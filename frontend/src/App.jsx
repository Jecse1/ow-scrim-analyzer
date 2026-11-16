import React, { useState, useEffect, useMemo, useRef } from "react";
import axios from "axios";
import {
  LayoutDashboard, History, Users, BarChart3, Moon, Sun, Upload, AlertCircle, Globe, User, Zap, Skull, Crosshair, Swords, Map as MapIcon, ChevronDown, Ban, Menu, X, Network, Sparkles
} from "lucide-react";

import { ThemeProvider, useTheme, themes, FIXED_COLORS } from "./ThemeContext";
import { LanguageProvider, useLanguage } from "./LanguageContext";
import { VodProvider, useVod } from "./VodPlayerContext";
import { computeFights } from "./utils/fightAnalysis";
import { fetchCached, invalidateApiCache, onLoadError } from "./utils/apiCache";
import { APP_NAME } from "./config";
import { precheckLine } from "./utils/precheckText";

import ScrimSessions from "./ScrimSessions";
import ScrimDetail from "./ScrimDetail";
import MatchStats from "./MatchStats";
import ScrimModal from "./ScrimModal";
import UploadIssueBanner from "./UploadIssueBanner";
import { snapshotFile, classifyUploads, uploadFailReason } from "./utils/registerFlow";
import OverallStats from "./OverallStats";
import PlayerProfileView from "./PlayerProfileView";
import PlayerCompareView from "./PlayerCompareView";
import UltimateStats from "./UltimateStats";
import KillDeathStats from "./KillDeathStats";
import FirstFightStats from "./FirstFightStats";
import FightLabStats from "./FightLabStats";
import UltimateAnalysisStats from "./UltimateAnalysisStats";
import SkillScenesStats from "./SkillScenesStats";
import MapAnalysisStats from "./MapAnalysisStats";
import BanpickApp from "./banpick/BanpickApp";
import PlansHome from "./plans/PlansHome";
import PlanCanvasPage from "./plans/PlanCanvasPage";
import PrintSheet from "./plans/print/PrintSheet";
import { FlaskConical } from "lucide-react";
import { TANK_HEROES, SUPPORT_HEROES } from "./gameData";
import { ULT_KILL_WINDOW } from "./utils/analysisConstants";

class ErrorBoundary extends React.Component {
  constructor(props) {
    super(props);
    this.state = { hasError: false, error: null };
  }
  static getDerivedStateFromError(error) { return { hasError: true, error }; }
  componentDidCatch(error, info) { console.error("❌ UI Runtime Error:", error, info); }
  render() {
    if (this.state.hasError) {
      return (
        <div style={{ padding: 40, maxWidth: 1000, margin: "0 auto", color: FIXED_COLORS.dangerFixed }}>
          <div style={{ border: "1px solid rgba(239,68,68,0.35)", background: "rgba(239,68,68,0.08)", padding: "14px 16px", borderRadius: 12 }}>
            <div style={{ fontWeight: 900, marginBottom: 6 }}>System Error (Render Failed)</div>
            <div style={{ fontSize: 13, lineHeight: 1.5 }}>{String(this.state.error)}</div>
            <button onClick={() => window.location.reload()} style={{ marginTop: 12, background: themes.dark.surfaceHighlight, border: `1px solid ${themes.dark.borderHighlight}`, color: themes.dark.text, padding: "10px 14px", borderRadius: 10, cursor: "pointer", fontWeight: 800 }}>Reload Page</button>
          </div>
        </div>
      );
    }
    return this.props.children;
  }
}

function MainApp() {
  const { theme, toggleTheme, isDarkMode } = useTheme();
  const { t, setLanguage, language } = useLanguage();
  const { vodMode, setVodMode } = useVod();

  const [currentView, setCurrentView] = useState("home");
  const [activeScrimId, setActiveScrimId] = useState(null);
  const [activeMatchId, setActiveMatchId] = useState(null);
  const [activePlanMapId, setActivePlanMapId] = useState(null);
  const [activePrintBoardId, setActivePrintBoardId] = useState(null);

  const [isModalOpen, setIsModalOpen] = useState(false);
  const [uploading, setUploading] = useState(false);
  const [error, setError] = useState(null);
  const [uploadIssue, setUploadIssue] = useState(null); // 등록 후 업로드 실패 배너(UploadIssueBanner)
  const [loadIssue, setLoadIssue] = useState(null); // 통계 요청 504·네트워크 오류 배너(같은 배너, kind 'slow')
  useEffect(() => onLoadError(() => setLoadIssue({ kind: "slow" })), []);
  // 배너의 다시 불러오기: 페이지 새로고침은 대시보드로 돌아가므로, 지금 화면만 다시 마운트해 실패한 요청을 다시 보낸다
  // (fetchCached 는 실패한 URL 을 캐시에서 뺀다 — 성공한 응답은 그대로 재사용)
  const [reloadKey, setReloadKey] = useState(0);
  
  const [allScrims, setAllScrims] = useState([]);

  // 상단 네비 드롭다운 상태 (hover + click)
  //  - navHovered : 현재 마우스가 올라간 메인 키 (hover 열림, 데스크톱 전용)
  //  - navPinned  : 클릭으로 고정 열린 메인 키 (hover 벗어나도 유지, 재클릭/바깥클릭으로 닫힘)
  //  - navHoverItem : 드롭다운 하위 항목 hover 하이라이트용 키
  const [navHovered, setNavHovered] = useState(null);
  const [navPinned, setNavPinned] = useState(null);
  const [navHoverItem, setNavHoverItem] = useState(null);
  const navRef = useRef(null);

  // 모바일 네비(햄버거) 상태 — 인라인 스타일 코드베이스라 matchMedia로 폭 분기(768px 미만=모바일).
  //  - isMobile      : 현재 뷰포트가 모바일인지 (데스크톱은 기존 hover+click 드롭다운 그대로)
  //  - mobileMenuOpen: ☰ 드로어 펼침 여부
  //  - mobileExpanded: 모바일 메뉴에서 아코디언 펼친 그룹 키('stats'|'analysis'|null)
  const [isMobile, setIsMobile] = useState(() => typeof window !== "undefined" && window.matchMedia("(max-width: 767px)").matches);
  const [mobileMenuOpen, setMobileMenuOpen] = useState(false);
  const [mobileExpanded, setMobileExpanded] = useState(null);

  useEffect(() => {
    const mq = window.matchMedia("(max-width: 767px)");
    const onChange = (e) => {
      setIsMobile(e.matches);
      if (!e.matches) { setMobileMenuOpen(false); setMobileExpanded(null); } // 데스크톱 전환 시 드로어 닫기
    };
    mq.addEventListener("change", onChange);
    return () => mq.removeEventListener("change", onChange);
  }, []);

  // 바깥 클릭 시 고정 드롭다운 닫기 (mousedown → 다른 클릭 동작보다 먼저 처리)
  useEffect(() => {
    if (!navPinned) return;
    const onDocDown = (e) => {
      if (navRef.current && !navRef.current.contains(e.target)) {
        setNavPinned(null);
        setNavHovered(null);
      }
    };
    document.addEventListener("mousedown", onDocDown);
    return () => document.removeEventListener("mousedown", onDocDown);
  }, [navPinned]);

  const API_BASE = "";

  // full-events를 실제로 소비하는 탭: 궁극기 통계 / 킬데스 / 개인 통계 / 선수 비교.
  // 그 외 탭에서는 발사하지 않고, fetchCached라 세션당 1회만 네트워크를 탄다.
  const FULL_EVENTS_VIEWS = ["ultimates", "killdeath", "personal", "compare"];
  useEffect(() => {
    if (!FULL_EVENTS_VIEWS.includes(currentView)) return;
    let alive = true;
    fetchCached(`${API_BASE}/api/scrims/full-events`)
      .then((data) => { if (alive) setAllScrims(data || []); })
      .catch((err) => console.error("❌ Failed to fetch all scrims:", err));
    return () => { alive = false; };
  }, [currentView, reloadKey]);

  const dynamicPlayersData = useMemo(() => {
    if (!allScrims || allScrims.length === 0) return [];

    const playerMap = {};

    // 영웅 역할 분류 (역할 판정 + 궁당 킬 집계 방식 분기에 공용 사용)
    // [STEP2] TANK_HEROES/SUPPORT_HEROES 는 gameData(SSOT) 파생값(역할별 roleForms). 판정 로직 보존.
    const heroRole = (h) => TANK_HEROES.includes(h) ? '탱크' : SUPPORT_HEROES.includes(h) ? '지원' : '딜러';

    // 궁 사용 후 ULT_KILL_WINDOW초(utils/analysisConstants) 내의 결정타를 '궁극기로 만들어낸 결정타'로 간주 (힐러용)
    // 궁극기 한타 분석 (이벤트 기반): playerName -> heroName -> { uses, ultKillsAbility, ultKillsWindow, fights, fightWins }
    //  - uses           : ultimate_start 이벤트 수 (궁 사용 횟수)
    //  - ultKillsAbility : 궁 스킬(ability='Ultimate')로 직접 처치한 결정타 수 (딜러/탱커용)
    //  - ultKillsWindow  : 궁 사용 후 ULT_KILL_WINDOW초 내에 그 선수가 만든 결정타 수 (힐러용)
    //  - fights          : 그 선수가 궁을 쓴 한타 수 (무승부 제외)
    //  - fightWins       : 그 중 승리한 한타 수
    const ultEventMap = {};
    const getUE = (pn, hn) => {
      if (!ultEventMap[pn]) ultEventMap[pn] = {};
      if (!ultEventMap[pn][hn]) ultEventMap[pn][hn] = { uses: 0, ultKillsAbility: 0, ultKillsWindow: 0, fights: 0, fightWins: 0 };
      return ultEventMap[pn][hn];
    };

    // /api/scrims/full-events 는 최신순(date DESC)으로 내려오므로, 시간순(오래된→최신)으로
    // 뒤집어서 집계한다. 이래야 recentTrend가 시간순으로 쌓이고(차트 왼→오 = 과거→현재),
    // team 덮어쓰기도 가장 최근 스크림 기준이 된다.
    const chronologicalScrims = [...allScrims].sort((a, b) => {
      const dc = (a.date || "").localeCompare(b.date || "");
      return dc !== 0 ? dc : (a.id || "").localeCompare(b.id || "");
    });

    chronologicalScrims.forEach(scrim => {
      const scrimName = scrim.scrim_name || scrim.date;
      
      scrim.matches?.forEach(match => {
        match.stats?.forEach(stat => {
          const pName = stat.player_name;
          if (!pName || pName === "Unknown") return;

          if (!playerMap[pName]) {
            const role = heroRole(stat.hero_name);

            playerMap[pName] = {
              id: pName, name: pName, role: role, 
              team: stat.team_name, // 동적 팀 필터링
              _raw: { elims: 0, deaths: 0, fb: 0, heroDmg: 0, heal: 0, mitigated: 0, ultUsed: 0, playTime: 0, matchCount: 0, wins: 0 },
              overview: { kd: 0, damagePer10: 0, healPer10: 0, mitigatedPer10: 0, fbPer10: 0, ultUsedPerMatch: 0, winRate: 0 },
              heroPool: {}, recentTrend: [] 
            };
          } else {
             playerMap[pName].team = stat.team_name; 
          }

          const p = playerMap[pName];
          const playTimeSec = Number(stat.hero_time_played) || 0;
          const deaths = Number(stat.deaths) || 0;
          const fb = Number(stat.final_blows) || 0;
          
          p._raw.elims += Number(stat.eliminations) || 0;
          p._raw.fb += fb;
          p._raw.deaths += deaths;
          p._raw.heroDmg += Number(stat.hero_damage_dealt) || 0;
          p._raw.heal += Number(stat.healing_dealt) || 0;
          p._raw.mitigated += Number(stat.damage_blocked) || 0;
          p._raw.ultUsed += Number(stat.ultimates_used) || 0;
          p._raw.playTime += playTimeSec;
          
          if (!p._processedMatches) p._processedMatches = new Set();
          if (!p._processedMatches.has(match.id)) {
             p._raw.matchCount += 1;
             if (match.winner === stat.team_name) p._raw.wins += 1;
             p._processedMatches.add(match.id);
             
             // K/D = FB / max(1, D) — 0데스도 나눗셈 생략 없이 동일 공식(값은 같지만 규칙 일관).
             // 라벨에 세트 번호를 붙여 같은 세션의 세트들이 x축·툴팁에서 구분되게 한다.
             const matchKd = fb / Math.max(1, deaths);
             p.recentTrend.push({
               match: `${scrimName} · ${match.match_index != null ? match.match_index : '?'}세트`,
               kd: Number(matchKd.toFixed(2)), fb, deaths,
             });
          }

          const hName = stat.hero_name;
          if (!p.heroPool[hName]) {
            p.heroPool[hName] = { hero: hName, playTime: 0, wins: 0, matches: 0, fb: 0, deaths: 0, elims: 0, ultEarned: 0 };
          }
          p.heroPool[hName].playTime += playTimeSec;
          p.heroPool[hName].fb += fb;
          p.heroPool[hName].deaths += deaths;
          p.heroPool[hName].elims += Number(stat.eliminations) || 0;
          p.heroPool[hName].ultEarned += Number(stat.ultimates_earned) || 0;
          p.heroPool[hName].matches += 1;
          if (match.winner === stat.team_name) p.heroPool[hName].wins += 1;
        });

        // 궁극기 한타 분석 (라운드별): (선수,영웅)별로 궁 사용수 · 궁으로 만들어낸 결정타 · 한타 승패 집계
        const t1 = match.team1_name || match.team_1_name || "1팀";
        const t2 = match.team2_name || match.team_2_name || "2팀";
        const isT1 = (tn) => tn === t1 || tn === "1팀" || tn === "Team 1";
        const isT2 = (tn) => tn === t2 || tn === "2팀" || tn === "Team 2";
        const sideOf = (tn) => isT1(tn) ? 1 : isT2(tn) ? 2 : 0;

        (match.rounds || []).forEach(rnd => {
          const evs = rnd.events || [];

          // (1) 궁 사용수 + 궁당 킬 (두 방식 모두 집계, 표시는 영웅 역할로 선택)
          //     - ultKillsAbility: 궁 스킬로 직접 처치 (딜러/탱커)
          //     - ultKillsWindow : 궁 사용 후 ULT_KILL_WINDOW초 내 그 선수의 결정타 (힐러)
          const ultStarts = {}; // "player|hero" -> [timestamp...]
          evs.forEach(ev => {
            if (ev.event_type === 'ultimate_start' && ev.player_name && ev.player_hero) {
              getUE(ev.player_name, ev.player_hero).uses += 1;
              const key = ev.player_name + '|' + ev.player_hero;
              if (!ultStarts[key]) ultStarts[key] = [];
              ultStarts[key].push(ev.timestamp);
            }
          });
          evs.forEach(ev => {
            if (ev.event_type !== 'kill') return;
            const pn = ev.player_name, hn = ev.player_hero;
            if (!pn || !hn) return;
            const m = getUE(pn, hn);
            if (ev.ability === 'Ultimate') m.ultKillsAbility += 1;
            const starts = ultStarts[pn + '|' + hn];
            if (starts && starts.some(s => ev.timestamp >= s && ev.timestamp <= s + ULT_KILL_WINDOW)) {
              m.ultKillsWindow += 1;
            }
          });

          // (2) 궁 사용 한타 승률: 그 선수가 궁을 쓴 한타 중 승리 비율 (무승부 제외)
          computeFights(evs, t1, t2).forEach(f => {
            const winSide = sideOf(f.winner); // 1 / 2 / 0(무승부)
            if (winSide === 0) return;
            const usedSide = {}; // "player|hero" -> side (한타당 1회만)
            (f.events || []).forEach(ev => {
              if (ev.event_type === 'ultimate_start' && ev.player_name && ev.player_hero) {
                const key = ev.player_name + '|' + ev.player_hero;
                if (!(key in usedSide)) usedSide[key] = sideOf(ev.player_team);
              }
            });
            Object.entries(usedSide).forEach(([key, pside]) => {
              if (pside === 0) return;
              const sep = key.lastIndexOf('|');
              const m = getUE(key.slice(0, sep), key.slice(sep + 1));
              m.fights += 1;
              if (pside === winSide) m.fightWins += 1;
            });
          });
        });
      });
    });

    const result = Object.values(playerMap).map(p => {
      const minutes = p._raw.playTime / 60;
      const per10 = (val) => minutes > 0 ? (val / minutes) * 10 : 0;
      
      p.overview.kd = p._raw.fb / Math.max(1, p._raw.deaths);
      p.overview.damagePer10 = Math.round(per10(p._raw.heroDmg));
      p.overview.healPer10 = Math.round(per10(p._raw.heal));
      p.overview.mitigatedPer10 = Math.round(per10(p._raw.mitigated));
      p.overview.fbPer10 = Number(per10(p._raw.fb).toFixed(1));
      p.overview.ultUsedPerMatch = p._raw.matchCount > 0 ? (p._raw.ultUsed / p._raw.matchCount).toFixed(1) : 0;
      p.overview.winRate = p._raw.matchCount > 0 ? Math.round((p._raw.wins / p._raw.matchCount) * 100) : 0;

      p.heroPool = Object.values(p.heroPool)
        .map(h => {
          const hMin = h.playTime / 60;
          const uf = (ultEventMap[p.name] && ultEventMap[p.name][h.hero]) || null;
          // 궁당 킬: 딜러/탱커는 궁 스킬 직접 처치만, 힐러는 궁 사용 후 윈도우 내 결정타
          const ultKills = uf ? (heroRole(h.hero) === '지원' ? uf.ultKillsWindow : uf.ultKillsAbility) : 0;
          return {
            hero: h.hero, playTime: h.playTime,
            winRate: h.matches > 0 ? Math.round((h.wins / h.matches) * 100) : 0,
            kd: (h.fb / Math.max(1, h.deaths)).toFixed(2),
            // 궁극기 효율: 궁 1회당 궁당 킬 (역할별 집계 방식)
            ultEff: uf && uf.uses > 0 ? Number((ultKills / uf.uses).toFixed(2)) : null,
            ultUses: uf ? uf.uses : 0,
            ultKills,
            // 궁 사용 한타 승률: 그 선수가 궁을 쓴 한타 중 승리 비율 (무승부 제외, 표본 없으면 null)
            ultWinRate: uf && uf.fights > 0 ? Math.round((uf.fightWins / uf.fights) * 100) : null,
            ultFights: uf ? uf.fights : 0,
            // 평균 궁 충전 시간(초): 플레이 시간 ÷ 충전한 궁 수
            ultChargeSec: h.ultEarned > 0 ? Math.round(h.playTime / h.ultEarned) : null,
            ultEarned: h.ultEarned,
            // 영향력: 10분당 처치 관여(eliminations)
            impactPer10: hMin > 0 ? Number(((h.elims / hMin) * 10).toFixed(1)) : 0,
          };
        })
        .sort((a, b) => b.playTime - a.playTime)
        .slice(0, 5);

      // 최근 5경기로 자르지 않고 전체 경기를 시간순으로 유지한다.
      return p;
    });

    return result.sort((a, b) => a.name.localeCompare(b.name)); 
  }, [allScrims]);

  const goHome = () => { setCurrentView("home"); setActiveScrimId(null); setActiveMatchId(null); };
  const goSessions = () => { setCurrentView("sessions"); setActiveScrimId(null); setActiveMatchId(null); };
  const goOverall = () => { setCurrentView("overall"); setActiveScrimId(null); setActiveMatchId(null); };
  const goUltimates = () => { setCurrentView("ultimates"); setActiveScrimId(null); setActiveMatchId(null); };
  const goKillDeath = () => { setCurrentView("killdeath"); setActiveScrimId(null); setActiveMatchId(null); };
  const goFirstFight = () => { setCurrentView("firstfight"); setActiveScrimId(null); setActiveMatchId(null); };
  const goUltAnalysis = () => { setCurrentView("ultanalysis"); setActiveScrimId(null); setActiveMatchId(null); };
  const goSkillScenes = () => { setCurrentView("skillscenes"); setActiveScrimId(null); setActiveMatchId(null); };
  const goFightLab = () => { setCurrentView("fightlab"); setActiveScrimId(null); setActiveMatchId(null); };
  const goMapAnalysis = () => { setCurrentView("mapanalysis"); setActiveScrimId(null); setActiveMatchId(null); };
  const goPersonal = () => { setCurrentView("personal"); setActiveScrimId(null); setActiveMatchId(null); };
  const goBanpick = () => { setCurrentView("banpick"); setActiveScrimId(null); setActiveMatchId(null); };
  const goCompare = () => { setCurrentView("compare"); setActiveScrimId(null); setActiveMatchId(null); };
  const goPlans = () => { setCurrentView("plans"); setActiveScrimId(null); setActiveMatchId(null); };
  const goPlanCanvas = (planMapId) => { setActivePlanMapId(planMapId); setCurrentView("plan-canvas"); };
  const goPlanPrint = (boardId) => { setActivePrintBoardId(boardId); setCurrentView("plan-print"); };

  const goToScrim = (scrimId) => { setActiveScrimId(scrimId); setCurrentView("scrim"); };
  const goToMatch = (matchId) => { setActiveMatchId(matchId); setCurrentView("match"); };

  // "MM:SS" 또는 "HH:MM:SS" → 초. 빈값/파싱 불가 = null (수기 매치 VOD 구간용)
  const mmssToSec = (s) => {
    const parts = String(s || "").trim().split(":").map(Number);
    if (parts.length < 2 || parts.some(isNaN)) return null;
    return parts.reduce((acc, v) => acc * 60 + v, 0);
  };

  // 매치 1개 로그 업로드(등록·실패 매치 재시도 공용). file2 = 재시작으로 갈린 같은 맵의 다른 로그(선택) — 서버가 이어 붙인다
  const uploadMatchLog = (scrimId, matchIndex, file, file2 = null) => {
    const formData = new FormData();
    formData.append("scrim_id", scrimId);
    formData.append("match_index", matchIndex);
    formData.append("file", file);
    if (file2) formData.append("file2", file2);
    return axios.post(`${API_BASE}/api/matches/upload`, formData, {
      headers: { "Content-Type": "multipart/form-data" },
    });
  };

  // 등록 완료 신호(서버가 DISCORD_WEBHOOK_URL 설정 시 디스코드 알림) → 알림 표기 문구.
  // 실패해도 등록은 이미 끝났으므로 표기만 "실패".
  const sendComplete = async (scrimId) => {
    try {
      const done = await axios.post(`${API_BASE}/api/sessions/${encodeURIComponent(scrimId)}/complete`);
      return done.data?.webhook === "queued" ? t.notifySent : done.data?.webhook === "disabled" ? t.notifyDisabled : t.notifyFailed;
    } catch (completeErr) {
      console.warn("[complete] session complete call failed:", completeErr.response?.status ?? completeErr.message);
      return t.notifyFailed;
    }
  };

  const handleScrimSubmit = async (scrimData) => {
    setIsModalOpen(false);
    setUploading(true);
    setError(null);
    setUploadIssue((u) => (u?.kind === "partial" ? u : null)); // 재시도 대기 중인 배너는 남긴다
    try {
      const payload = {
        scrimName: scrimData.scrimName || "이름 없는 스크림",
        date: scrimData.date,
        startHour: scrimData.startHour || "00",
        endHour: scrimData.endHour || "00",
        matches: scrimData.matches.map((m) => {
          // 1팀명·2팀명 = 모달 자유 입력(로그 매치는 1팀명 자리 = 로그 첫 팀)
          const team1Name = (m.team1Name || "").trim();
          const team2Name = (m.team2Name || "").trim();
          // 모달은 승자·보정을 't1'/'t2' 슬롯으로 들고 있다 → 팀명으로
          const sideName = (v) => (v === "t1" ? team1Name : v === "t2" ? team2Name : (v || ""));
          return {
            map_name: m.map_name,
            videoUrl: m.videoUrl || "",
            team1Name: team1Name || "1팀",
            team2Name: team2Name || "2팀",
            start_time: m.start_time,
            end_time: m.end_time,
            result: m.result || "Unknown",
            hasPause: m.has_pause,
            pauses: m.pauses || [],
            // 승패 보정 — 등록자가 모달에서 수동 선택(맵 종류 무관). 미보정 = 빈값(서버에서 null 저장)
            winnerOverride: sideName(m.winner_override),
            // 수기(로그 없는) 매치: winner/score 직접 저장 + VOD 구간은 t=초 직접(MM:SS → 초 변환)
            source: m.source || "log",
            winner: m.source === "manual" ? sideName(m.winner) : "",
            score_t1: m.source === "manual" ? (Number(m.score_t1) || 0) : 0,
            score_t2: m.source === "manual" ? (Number(m.score_t2) || 0) : 0,
            videoStartSec: m.source === "manual" ? mmssToSec(m.start_time) : null,
            videoEndSec: m.source === "manual" ? mmssToSec(m.end_time) : null
          };
        }),
        files: []
      };

      const createRes = await axios.post(`${API_BASE}/api/scrim/manual-register`, payload);
      const newScrimId = createRes.data.scrim_id;

      // 로그 매치를 차례로 올린다. 한 매치가 실패해도 나머지는 계속 올리고, 결과를 모아 마무리를 가른다.
      let warnText = "";   // 매치별 로그 사전 검사 경고(있을 때만) — 완료 alert에 덧붙임
      const results = [];  // [{ index, ok, map?, reason? }] — 로그 매치만
      for (let i = 0; i < scrimData.matches.length; i++) {
        const file = scrimData.files?.[i];
        if (!file || scrimData.matches[i]?.source === "manual") continue;
        try {
          const res = await uploadMatchLog(newScrimId, i + 1, file, scrimData.files2?.[i] || null);
          const w = precheckLine(res.data, t);
          // 경고·미확정 사유가 여러 줄이면 줄마다 매치 번호를 붙인다
          for (const l of w.split("\n").filter(Boolean)) warnText += `\n#${i + 1} ${l}`;
          results.push({ index: i + 1, ok: true });
        } catch (upErr) {
          console.warn(`[upload] #${i + 1} failed:`, upErr.response?.status ?? upErr.message);
          results.push({ index: i + 1, ok: false, map: scrimData.matches[i].map_name, reason: uploadFailReason(upErr) });
        }
      }
      invalidateApiCache(); // 등록 결과 반영 → 공유 fetch 캐시 무효화 (다음 접근부터 재요청)
      setAllScrims([]); // 이미 로드된 full-events 상태도 초기화 (소비 탭 재진입 시 새로 로드)
      const outcome = classifyUploads(results);
      const issueBase = { scrimId: newScrimId, scrimName: payload.scrimName, failed: outcome.failed };

      if (outcome.kind === "none") {
        // 로그가 하나도 안 올라감 → 방금 만든 세션을 지워 빈 세션이 목록에 남지 않게 한다(완료 신호 없음)
        let deleted = true;
        try {
          await axios.delete(`${API_BASE}/api/sessions/${encodeURIComponent(newScrimId)}`);
        } catch (delErr) {
          deleted = false;
          console.warn("[register] auto delete failed:", delErr.response?.status ?? delErr.message);
        }
        invalidateApiCache();
        setUploadIssue({ kind: "cancelled", ...issueBase, deleted });
        return;
      }
      if (outcome.kind === "partial") {
        // 세션은 유지하고 실패 매치만 배너에서 다시 올린다. 완료 신호는 전부 올라간 뒤 1회.
        setUploadIssue({ kind: "partial", ...issueBase, busy: null });
        goSessions();
        return;
      }

      // 전부 성공 → 등록 완료 신호 1회
      const notify = await sendComplete(newScrimId);
      alert(`${t.success}\n${t.notifyLabel}${notify}${warnText}`);
      goSessions();
    } catch (err) {
      let errMsg = err.message;
      if (err.response?.data?.detail) errMsg = JSON.stringify(err.response.data.detail, null, 2);
      setError(`Upload Failed: ${errMsg} (${t.notifyNotSent})`);
    } finally { setUploading(false); }
  };

  // 배너의 "실패 매치 재시도": 고른 파일(1~2개 — 2개면 재시작 로그 병합)을 메모리로 복사해 그 매치만 다시 올린다.
  // 남은 실패가 없으면 완료 신호 1회.
  const retryFailedMatch = async (matchIndex, picked, picked2 = null) => {
    const issue = uploadIssue;
    if (issue?.kind !== "partial" || issue.busy) return;
    setUploadIssue({ ...issue, busy: matchIndex });
    let reason = null;
    try {
      await uploadMatchLog(issue.scrimId, matchIndex, await snapshotFile(picked), picked2 ? await snapshotFile(picked2) : null);
    } catch (err) {
      console.warn(`[upload] retry #${matchIndex} failed:`, err.response?.status ?? err.message);
      reason = uploadFailReason(err);
    }
    invalidateApiCache();
    setAllScrims([]);
    const failed = reason
      ? issue.failed.map((f) => (f.index === matchIndex ? { ...f, reason } : f))
      : issue.failed.filter((f) => f.index !== matchIndex);
    if (failed.length > 0) {
      setUploadIssue({ ...issue, failed, busy: null });
      return;
    }
    const notify = await sendComplete(issue.scrimId);
    setUploadIssue({ kind: "resolved", scrimId: issue.scrimId, scrimName: issue.scrimName, failed: [], notify });
  };

  const navButtonStyle = (isActive) => ({
    background: isActive ? theme.surfaceHighlight : "transparent",
    color: isActive ? theme.text : theme.textSub,
    border: "none", padding: "8px 12px", borderRadius: "6px", cursor: "pointer",
    display: "flex", alignItems: "center", gap: "8px", transition: "all 0.2s",
    fontWeight: isActive ? 600 : 500,
  });

  // 4개 메인 + 드롭다운 구조. 하위 항목 순서는 확정 분류 그대로.
  const NAV_ITEMS = [
    { key: "dashboard", label: t.dashboard, Icon: LayoutDashboard, onSelect: goHome, activeViews: ["home"] },
    { key: "sessions", label: t.sessions, Icon: History, onSelect: goSessions, activeViews: ["sessions", "scrim", "match"] },
    {
      key: "stats", label: t.navGroupStats, Icon: BarChart3, children: [
        { key: "overall", label: t.overall, Icon: BarChart3, onSelect: goOverall },
        { key: "personal", label: t.navPersonal, Icon: User, onSelect: goPersonal },
        { key: "killdeath", label: t.navKillDeath, Icon: Skull, onSelect: goKillDeath },
        { key: "ultimates", label: t.navUltimateStats, Icon: Zap, onSelect: goUltimates },
        { key: "compare", label: t.navCompare, Icon: Users, onSelect: goCompare },
        { key: "firstfight", label: t.navFirstFight, Icon: Swords, onSelect: goFirstFight },
      ],
    },
    {
      key: "analysis", label: t.navGroupAnalysis, Icon: FlaskConical, children: [
        { key: "mapanalysis", label: t.navMapAnalysis, Icon: MapIcon, onSelect: goMapAnalysis },
        { key: "fightlab", label: t.navFightLab, Icon: FlaskConical, onSelect: goFightLab },
        { key: "ultanalysis", label: t.navUltAnalysis, Icon: Crosshair, onSelect: goUltAnalysis },
        { key: "skillscenes", label: t.navSkillScenes, Icon: Sparkles, onSelect: goSkillScenes },
      ],
    },
    { key: "banpick", label: t.navBanpick, Icon: Ban, onSelect: goBanpick, activeViews: ["banpick"] },
    { key: "plans", label: t.navPlans, Icon: Network, onSelect: goPlans, activeViews: ["plans", "plan-canvas", "plan-print"] },
  ];

  const groupOf = (k) => NAV_ITEMS.find((i) => i.key === k);
  const isGroupActive = (item) =>
    item.children ? item.children.some((c) => c.key === currentView) : item.activeViews.includes(currentView);
  // hover가 있으면 hover 우선(다른 메인으로 즉시 전환), 없으면 클릭 고정(pinned) 유지.
  // hover한 메인에 드롭다운이 없으면(대시보드/세션) 열린 드롭다운은 닫힌다.
  const effectiveOpen = navHovered != null ? (groupOf(navHovered)?.children ? navHovered : null) : navPinned;

  // 바깥 래퍼: 버튼에 딱 붙여(top:100%) 배치하고 6px 간격을 투명 paddingTop 으로 채운다.
  //  → 버튼→드롭다운 이동 중 마우스가 항상 이 요소(=nav의 자식) 위에 있어 hover가 끊기지 않음.
  const dropdownStyle = (open) => ({
    position: "absolute", top: "100%", left: 0, minWidth: "184px", paddingTop: "6px", zIndex: 1000,
    opacity: open ? 1 : 0, visibility: open ? "visible" : "hidden",
    transform: open ? "translateY(0)" : "translateY(-4px)",
    transition: "opacity 0.13s ease, transform 0.13s ease, visibility 0.13s ease",
  });
  // 안쪽 카드: 실제 보이는 드롭다운 박스.
  const dropdownCardStyle = {
    background: theme.surface, border: `1px solid ${theme.border}`, borderRadius: "10px",
    padding: "6px", boxShadow: "0 10px 28px rgba(0,0,0,0.30)",
    display: "flex", flexDirection: "column", gap: "2px",
  };

  const itemStyle = (childKey) => {
    const active = currentView === childKey;
    const hot = navHoverItem === childKey;
    return {
      background: active || hot ? theme.surfaceHighlight : "transparent",
      color: active ? theme.text : theme.textSub,
      border: "none", padding: "8px 12px", borderRadius: "6px", cursor: "pointer",
      display: "flex", alignItems: "center", gap: "8px", transition: "all 0.15s",
      fontWeight: active ? 600 : 500, fontSize: "14px", whiteSpace: "nowrap",
      textAlign: "left", width: "100%",
    };
  };

  // 모바일 드로어 메뉴 항목/하위항목 스타일 (터치 44px 이상)
  const mobileItemStyle = (active) => ({
    display: "flex", alignItems: "center", gap: "12px", width: "100%", minHeight: "48px",
    padding: "10px 16px", background: active ? theme.surfaceHighlight : "transparent",
    color: active ? theme.text : theme.textSub, border: "none", borderRadius: "8px",
    cursor: "pointer", fontSize: "15px", fontWeight: active ? 600 : 500, textAlign: "left",
  });
  const mobileSubItemStyle = (active) => ({
    ...mobileItemStyle(active), minHeight: "44px", paddingLeft: "44px", fontSize: "14px",
  });
  const closeMobileMenu = () => { setMobileMenuOpen(false); setMobileExpanded(null); };

  const Navbar = () => (
    <>
      <header style={{ display: "flex", alignItems: "center", justifyContent: "space-between", padding: isMobile ? "0 16px" : "0 32px", height: "64px", borderBottom: `1px solid ${theme.border}`, backgroundColor: theme.surface, position: "sticky", top: 0, zIndex: 50 }}>
        <div style={{ display: "flex", alignItems: "center", gap: "40px" }}>
          <div onClick={goHome} style={{ fontSize: "18px", fontWeight: "800", cursor: "pointer", background: "linear-gradient(to right, #3b82f6, #8b5cf6)", WebkitBackgroundClip: "text", WebkitTextFillColor: "transparent" }}>
          {APP_NAME}
          </div>
          {/* 데스크톱: 기존 hover+click 드롭다운 네비 (모바일에서는 숨김 → 햄버거로 대체) */}
          {!isMobile && (
          <nav
            ref={navRef}
            onMouseLeave={() => setNavHovered(null)}
            onKeyDown={(e) => { if (e.key === "Escape") { setNavPinned(null); setNavHovered(null); } }}
            style={{ display: "flex", gap: "8px", fontSize: "14px", fontWeight: 500 }}
          >
            {NAV_ITEMS.map((item) => {
              const open = !!item.children && effectiveOpen === item.key;
              const active = isGroupActive(item);
              return (
                <div key={item.key} style={{ position: "relative" }} onMouseEnter={() => setNavHovered(item.key)}>
                  <button
                    onClick={item.children
                      ? () => { setNavHovered(null); setNavPinned((p) => (p === item.key ? null : item.key)); }
                      : () => { item.onSelect(); setNavPinned(null); setNavHovered(null); }}
                    aria-haspopup={item.children ? "true" : undefined}
                    aria-expanded={item.children ? open : undefined}
                    style={navButtonStyle(active || open)}
                  >
                    <item.Icon size={16} /> {item.label}
                    {item.children && (
                      <ChevronDown size={14} style={{ marginLeft: "-2px", transition: "transform 0.15s ease", transform: open ? "rotate(180deg)" : "none" }} />
                    )}
                  </button>
                  {item.children && (
                    <div role="menu" style={dropdownStyle(open)}>
                      <div style={dropdownCardStyle}>
                        {item.children.map((c) => (
                          <button
                            key={c.key}
                            role="menuitem"
                            tabIndex={open ? 0 : -1}
                            onClick={() => { c.onSelect(); setNavPinned(null); setNavHovered(null); setNavHoverItem(null); }}
                            onMouseEnter={() => setNavHoverItem(c.key)}
                            onMouseLeave={() => setNavHoverItem(null)}
                            style={itemStyle(c.key)}
                          >
                            <c.Icon size={16} /> {c.label}
                          </button>
                        ))}
                      </div>
                    </div>
                  )}
                </div>
              );
            })}
          </nav>
          )}
        </div>
        <div style={{ display: "flex", alignItems: "center", gap: "12px" }}>
          {/* VOD 재생 방식 토글: 플레이어(앱 내 embed 모달) / 새 탭(기존 watch&t=) — localStorage 'vodMode' */}
          {!isMobile && (
            <div style={{ background: theme.surfaceHighlight, padding: "6px 10px", borderRadius: "8px", display: "flex", alignItems: "center", gap: "6px" }}>
              <span style={{ fontSize: "12px", fontWeight: "bold", color: theme.textSub }}>{t.vodModeLabel}:</span>
              {[["player", t.vodModePlayer], ["tab", t.vodModeTab]].map(([val, label]) => (
                <button key={val} onClick={() => setVodMode(val)}
                  style={{ background: vodMode === val ? theme.text : "transparent", color: vodMode === val ? theme.bg : theme.textSub, border: "none", borderRadius: "6px", padding: "4px 10px", fontSize: "12px", fontWeight: "bold", cursor: "pointer" }}>
                  {label}
                </button>
              ))}
            </div>
          )}
          {/* [i18n zh] 언어 선택 드롭다운(KO/EN/中文). 3언어부터는 토글 대신 select. */}
          <div style={{ background: theme.surfaceHighlight, padding: "8px 12px", borderRadius: "8px", display: "flex", alignItems: "center", gap: "6px", color: theme.text }}>
            <Globe size={18} />
            <select
              value={language}
              onChange={(e) => setLanguage(e.target.value)}
              aria-label="Language"
              // 네이티브 <option> 팝업이 페이지 글자색만 상속하고 배경은 브라우저 기본(라이트)을 써서
              // 다크 테마에서 흰 배경+흰 글씨가 되는 문제 방지: colorScheme + option 배경/글자색 명시
              style={{ background: "transparent", border: "none", outline: "none", cursor: "pointer", color: theme.text, fontSize: "13px", fontWeight: "bold", appearance: "auto", colorScheme: isDarkMode ? "dark" : "light" }}
            >
              <option value="ko" style={{ background: theme.surfaceHighlight, color: theme.text }}>KO</option>
              <option value="en" style={{ background: theme.surfaceHighlight, color: theme.text }}>EN</option>
              <option value="zh" style={{ background: theme.surfaceHighlight, color: theme.text }}>中文</option>
            </select>
          </div>
          <button onClick={toggleTheme} style={{ background: theme.surfaceHighlight, border: "none", padding: "8px", cursor: "pointer", borderRadius: "50%", display: "flex", alignItems: "center", justifyContent: "center" }}>{isDarkMode ? <Moon size={20} color={theme.textSub} /> : <Sun size={20} color="#f59e0b" />}</button>
          {/* 모바일: 햄버거 토글 (☰ ↔ ✕) */}
          {isMobile && (
            <button
              onClick={() => setMobileMenuOpen((o) => !o)}
              aria-label={mobileMenuOpen ? "메뉴 닫기" : "메뉴 열기"}
              aria-expanded={mobileMenuOpen}
              style={{ background: theme.surfaceHighlight, border: "none", padding: "8px", cursor: "pointer", borderRadius: "8px", display: "flex", alignItems: "center", justifyContent: "center", minWidth: "44px", minHeight: "44px", color: theme.text }}
            >
              {mobileMenuOpen ? <X size={22} /> : <Menu size={22} />}
            </button>
          )}
        </div>
      </header>

      {/* 모바일 드로어: 헤더 아래 전체 폭 세로 메뉴 + 바깥(백드롭) 탭으로 닫기 */}
      {isMobile && mobileMenuOpen && (
        <>
          <div
            onClick={closeMobileMenu}
            style={{ position: "fixed", top: "64px", left: 0, right: 0, bottom: 0, background: "rgba(0,0,0,0.45)", zIndex: 45 }}
          />
          <nav
            aria-label="모바일 메뉴"
            style={{ position: "fixed", top: "64px", left: 0, right: 0, zIndex: 46, background: theme.surface, borderBottom: `1px solid ${theme.border}`, boxShadow: "0 12px 28px rgba(0,0,0,0.30)", padding: "8px", display: "flex", flexDirection: "column", gap: "2px", maxHeight: "calc(100vh - 64px)", overflowY: "auto" }}
          >
            {NAV_ITEMS.map((item) => {
              if (!item.children) {
                const active = isGroupActive(item);
                return (
                  <button key={item.key} onClick={() => { item.onSelect(); closeMobileMenu(); }} style={mobileItemStyle(active)}>
                    <item.Icon size={18} /> {item.label}
                  </button>
                );
              }
              const expanded = mobileExpanded === item.key;
              const groupActive = isGroupActive(item);
              return (
                <div key={item.key}>
                  <button
                    onClick={() => setMobileExpanded((k) => (k === item.key ? null : item.key))}
                    aria-expanded={expanded}
                    style={mobileItemStyle(groupActive)}
                  >
                    <item.Icon size={18} /> {item.label}
                    <ChevronDown size={16} style={{ marginLeft: "auto", transition: "transform 0.15s ease", transform: expanded ? "rotate(180deg)" : "none" }} />
                  </button>
                  {expanded && item.children.map((c) => (
                    <button key={c.key} onClick={() => { c.onSelect(); closeMobileMenu(); }} style={mobileSubItemStyle(currentView === c.key)}>
                      <c.Icon size={16} /> {c.label}
                    </button>
                  ))}
                </div>
              );
            })}
          </nav>
        </>
      )}
    </>
  );

  const renderView = () => {
    if (currentView === "home") {
        return (
            <div style={{ display: "flex", flexDirection: "column", alignItems: "center", justifyContent: "center", height: "calc(100vh - 64px)" }}>
              <div style={{ textAlign: "center", maxWidth: "600px", padding: "0 20px" }}>
                <h2 style={{ marginBottom: "16px", fontSize: "32px", fontWeight: "800", color: theme.text }}>{t.title}</h2>
                <p style={{ color: theme.textSub, marginBottom: "40px", fontSize: "16px", lineHeight: "1.6" }}>{t.desc}<br />{t.desc2}</p>
                <div style={{ display: "flex", flexDirection: isMobile ? "column" : "row", gap: isMobile ? "12px" : "16px", justifyContent: "center", alignItems: "center" }}>
                  <button onClick={() => setIsModalOpen(true)} disabled={uploading} style={{ background: theme.text, color: theme.bg, border: "none", padding: "14px 32px", borderRadius: "8px", cursor: "pointer", display: "flex", alignItems: "center", justifyContent: "center", gap: "10px", fontSize: "15px", fontWeight: "700", width: isMobile ? "100%" : "auto" }}>
                    {uploading ? t.uploading : <><Upload size={20} /> {t.createScrim}</>}
                  </button>
                  <button onClick={goSessions} style={{ background: theme.surfaceHighlight, color: theme.text, border: `1px solid ${theme.borderHighlight}`, padding: "14px 32px", borderRadius: "8px", cursor: "pointer", display: "flex", alignItems: "center", justifyContent: "center", gap: "10px", fontSize: "15px", fontWeight: "600", width: isMobile ? "100%" : "auto" }}>
                    <History size={20} /> {t.viewHistory}
                  </button>
                </div>
                {error && <div style={{ marginTop: "32px", color: theme.danger, background: isDarkMode ? "rgba(239, 68, 68, 0.1)" : "#fee2e2", padding: "12px 20px", borderRadius: "8px", display: "inline-flex", alignItems: "center", gap: "8px", fontSize: "14px" }}><AlertCircle size={16} /> {error}</div>}
              </div>
            </div>
          );
    }
    if (currentView === "sessions") return <ScrimSessions onSelectScrim={goToScrim} />;
    if (currentView === "scrim") return <ScrimDetail scrimId={activeScrimId} onSelectMatch={goToMatch} onBack={goSessions} onGoOverall={goOverall} />;
    if (currentView === "match") return <MatchStats matchId={activeMatchId} onBack={() => goToScrim(activeScrimId)} />;
    if (currentView === "overall") return <OverallStats onBack={goHome} onGoSessions={goSessions} />;
    if (currentView === "ultimates") return <UltimateStats allScrims={allScrims} />;
    if (currentView === "killdeath") return <KillDeathStats allScrims={allScrims} />;
    if (currentView === "firstfight") return <FirstFightStats />;
    if (currentView === "fightlab") return <FightLabStats />;
    if (currentView === "ultanalysis") return <UltimateAnalysisStats />;
    if (currentView === "skillscenes") return <SkillScenesStats />;
    if (currentView === "mapanalysis") return <MapAnalysisStats onGoSession={goToScrim} />;
    if (currentView === "banpick") return <BanpickApp />;
    if (currentView === "plans") return <PlansHome onOpenMap={goPlanCanvas} onPrint={goPlanPrint} />;
    if (currentView === "plan-canvas") return <PlanCanvasPage planMapId={activePlanMapId} onBack={goPlans} onOpenMap={goPlanCanvas} />;
    if (currentView === "plan-print") return <PrintSheet boardId={activePrintBoardId} onBack={goPlans} />;
    if (currentView === "personal") return <div style={{ padding: '24px' }}><PlayerProfileView playersData={dynamicPlayersData} /></div>;
    if (currentView === "compare") return <div style={{ padding: '24px' }}><PlayerCompareView playersData={dynamicPlayersData} /></div>;

    return <div>404 Not Found</div>;
  };

  return (
    <div style={{ minHeight: "100vh", backgroundColor: theme.bg, color: theme.text, fontFamily: '-apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif' }}>
      <Navbar />
      <ErrorBoundary key={reloadKey}>{renderView()}</ErrorBoundary>
      <ScrimModal isOpen={isModalOpen} onClose={() => setIsModalOpen(false)} onSubmit={handleScrimSubmit} />
      {/* 업로드 결과(재시도 대기일 수 있음)가 먼저, 닫으면 통계 로딩 실패 배너 */}
      <UploadIssueBanner issue={uploadIssue || loadIssue} onRetry={retryFailedMatch} onReload={() => { setLoadIssue(null); setReloadKey((k) => k + 1); }}
        onDismiss={() => (uploadIssue ? setUploadIssue(null) : setLoadIssue(null))} />
    </div>
  );
}

export default function App() {
  return (
    <ThemeProvider>
      <LanguageProvider>
        <VodProvider>
          <MainApp />
        </VodProvider>
      </LanguageProvider>
    </ThemeProvider>
  );
}