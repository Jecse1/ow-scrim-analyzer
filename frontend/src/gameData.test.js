import { describe, it, expect } from 'vitest';
import heroesDoc from '@gamedata/heroes.json';
import { HEROES, KNOWN_HERO_NAMES, getHeroByName, getRole, getSkillName, getDisplayName, BANPICK_HEROES, resolveMapEntry } from './gameData';

// OverallStats 의 판정식과 같은 정규화(공백 제거 + 소문자)
const normalize = (str) => (str || '').replace(/\s+/g, '').toLowerCase();
const isKnown = (text) => KNOWN_HERO_NAMES.some((h) => normalize(text) === normalize(h));

// 정본 파생으로 바꾸기 전 OverallStats 에 손으로 적혀 있던 목록(2026-12-09) — 전부 그대로 인식돼야 한다.
const LEGACY_KNOWN_HEROES = ['디바', '둠피스트', '정커퀸', '마우가', '오리사', '라마트라', '라인하르트', '로드호그', '시그마', '윈스턴', '레킹볼', '자리야', '해저드', '애쉬', '바스티온', '캐서디', '에코', '겐지', '한조', '정크랫', '메이', '파라', '리퍼', '소전', '솔저76', '솜브라', '시메트라', '토르비욘', '트레이서', '위도우메이커', '벤처', '벤데타', '프레야', '시온', '아나', '바티스트', '브리기테', '일리아리', '주노', '키리코', '라이프위버', '루시우', '메르시', '모이라', '젠야타', '우양', '제트팩 캣', '미즈키', '엠레', '디몬', 'D.Mon'];

describe('KNOWN_HERO_NAMES (정본 파생)', () => {
  it('예전 손 목록의 이름을 모두 인식한다', () => {
    expect(LEGACY_KNOWN_HEROES.filter((n) => !isKnown(n))).toEqual([]);
  });

  it('정본의 모든 영웅(logName·ko·en·displayKo·aliases)을 포함한다', () => {
    for (const h of HEROES) {
      for (const f of [h.logName, h.ko, h.en, h.displayKo, ...(h.aliases || [])].filter(Boolean)) {
        expect(isKnown(f), `${h.id}: ${f}`).toBe(true);
      }
    }
    for (const n of ['도미나', '안란', '시에라', '독트린', 'Doctrine', '허드슨', 'Hudson']) expect(isKnown(n), n).toBe(true);
  });

  it('목록의 모든 표기가 같은 영웅으로 해석된다', () => {
    expect(KNOWN_HERO_NAMES.filter((n) => !getHeroByName(n))).toEqual([]);
  });
});

describe('허드슨', () => {
  it('역할 판정 = damage, 표시명', () => {
    expect(getRole('허드슨')).toBe('damage');
    expect(getRole('Hudson')).toBe('damage');
    expect(getDisplayName('Hudson', 'ko')).toBe('허드슨');
    expect(getDisplayName('허드슨', 'en')).toBe('Hudson');
    expect(getDisplayName('허드슨', 'zh')).toBe('Hudson'); // zh 표기 없음 → en 폴백
  });

  it('스킬 이름 네 칸', () => {
    const ko = { 'Ability 1': '고공 이동', 'Ability 2': '주먹다짐', Ultimate: '소등', 'Secondary Fire': '전천후 우산' };
    const en = { 'Ability 1': 'High Line', 'Ability 2': 'Roughhouse', Ultimate: 'Lights Out', 'Secondary Fire': 'Weatherproof' };
    for (const k of Object.keys(ko)) {
      expect(getSkillName('허드슨', k, 'ko')).toBe(ko[k]);
      expect(getSkillName('Hudson', k, 'en')).toBe(en[k]);
      expect(getSkillName('허드슨', k, 'zh')).toBe(en[k]); // skillsZh 없음 → skillsEn 폴백
    }
  });

  it('밴픽 그리드: 공격 묶음의 마지막', () => {
    const dmg = BANPICK_HEROES.filter((h) => h.role === 'Damage').map((h) => h.id);
    expect(dmg[dmg.length - 1]).toBe('hudson');
    expect(BANPICK_HEROES.find((h) => h.id === 'hudson')).toEqual({ id: 'hudson', name: '허드슨', role: 'Damage' });
  });

  it('banpick.order 는 겹치지 않는다', () => {
    const orders = heroesDoc.heroes.filter((h) => h.banpick).map((h) => h.banpick.order);
    expect(new Set(orders).size).toBe(orders.length);
  });
});

describe('resolveMapEntry — 수기 매치 모드 라벨', () => {
  it('소문자 영문·띄어쓰기 다른 표기도 같은 맵의 모드로 해석', () => {
    expect(resolveMapEntry('dorado')?.modeLabelKo).toBe('호위');
    expect(resolveMapEntry('도라도 ')?.modeLabelKo).toBe('호위');
  });
});
