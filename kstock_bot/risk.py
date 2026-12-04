"""자금 관리 · 위험 검사 (Claude 가 뭐라고 하든 여기서 최종 확인).

매매 원칙
  1) 하루 최소 1% 는 먹는다 → 목표(+1%) 달성 후에는 수량 절반, 이익이 +0.5% 밑으로 밀리면 그날 신규 진입 중단
  2) 손실은 최소화 → 1회 손실 한도(잔고의 1%), 하루 손실 한도(-2%), 손절폭 상한, 손절가는 올리기만 가능,
                       오늘 손절한 종목 재진입 금지
  3) 너무 위험한 종목은 소액 → 위험 등급(normal/high/very_high)별로 손실 한도·비중을 줄임.
                                 Claude 가 '보통'이라 해도 숫자(급등률·시총·호가차이·투자경고)로 등급을 올림
수량은 Claude 가 아니라 여기서 계산한다.
"""
import json
import math
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional

from .brackets import split_tp1, net_exit_price
from .config import Config, SleeveConfig, USFilterConfig
from .models import Position
from .net import now_kst
from .px import ceil_px, floor_px

TIER_ORDER = ["a_grade", "normal", "high", "very_high"]
TIER_NAMES = {"a_grade": "A급", "normal": "보통", "high": "위험", "very_high": "아주 위험"}
_TIER_ALIASES = {"a": "a_grade", "a급": "a_grade", "a+": "a_grade", "a_plus": "a_grade", "best": "a_grade",
                 "보통": "normal", "low": "normal", "medium": "high", "위험": "high", "높음": "high",
                 "아주위험": "very_high", "아주 위험": "very_high", "매우위험": "very_high", "very high": "very_high",
                 "veryhigh": "very_high", "extreme": "very_high"}


def norm_tier(t) -> str:
    t = str(t or "normal").strip().lower()
    t = _TIER_ALIASES.get(t, t)
    return t if t in TIER_ORDER else "high"           # 모르는 값이면 보수적으로


def max_tier(*ts) -> str:
    return max((norm_tier(t) for t in ts), key=TIER_ORDER.index)


# ---------------------------------------------------------------- 규칙 엔진·백테스트용 (예전 방식)
def position_size(entry: float, stop: float, cfg: Config, capital_available: float) -> int:
    r = cfg.risk
    per_share = entry - stop
    if per_share <= 0 or entry <= 0:
        return 0
    by_risk = int(r.capital * r.risk_per_trade // per_share)
    by_weight = int(r.capital * r.max_position_weight // entry)
    by_cash = int(capital_available // entry)
    return max(0, min(by_risk, by_weight, by_cash))


# ---------------------------------------------------------------- 시장별 상태
@dataclass
class SleeveState:
    market: str = "KR"
    day: str = ""                       # 현재 세션 거래일 (시장 현지 날짜)
    start_budget: float = 0.0           # 오늘 세션 시작 때 운용 자금 (해당 통화)
    account_base_usd: float = 0.0
    base_fx: float = 0.0
    opening_pnl: float = 0.0
    realized_today: float = 0.0
    target_hit: bool = False            # 오늘 +1% 달성한 적 있음
    halted: str = ""                    # 오늘 신규 진입 중단 사유
    positions: Dict[str, Position] = field(default_factory=dict)
    stopped_today: List[str] = field(default_factory=list)
    entries_today: int = 0
    loss_streak: int = 0                # 연속 손절 횟수
    cooldown_until: str = ""            # 연속 손절 쿨다운 끝나는 시각

    def new_day(self, day: str, budget: float) -> None:
        if day == self.day:
            return
        self.account_base_usd = self.base_fx = self.opening_pnl = 0.0
        self.day, self.start_budget = day, budget
        self.realized_today, self.target_hit, self.halted = 0.0, False, ""
        self.stopped_today, self.entries_today = [], 0
        self.loss_streak, self.cooldown_until = 0, ""
        for p in self.positions.values():
            if p.mode == "SWING":
                p.swing_days += 1

    def open_pnl(self, prices: Dict[str, float]) -> float:
        out = 0.0
        for c, p in self.positions.items():
            px = prices.get(c) or p.entry
            out += (px - (p.cost_basis or p.entry)) * p.qty
        return out

    def day_pnl(self, prices: Dict[str, float]) -> float:
        return self.realized_today + self.open_pnl(prices)

    def day_pct(self, prices: Dict[str, float]) -> float:
        return self.day_pnl(prices) / self.start_budget if self.start_budget > 0 else 0.0

    def active_count(self) -> int:
        """동시 보유 한도에 세는 종목 수 (원래 갖고 있던 KEEP 종목은 제외)."""
        return sum(1 for p in self.positions.values() if p.mode != "KEEP")

    def open_risk(self) -> float:
        return sum(max(0.0, (p.entry - p.stop)) * p.qty for p in self.positions.values())

    def record_exit(self, code: str, qty: int, net_proceeds: float, stopped: bool = False) -> float:
        """실제 매도 대금(수수료·세금 뺀 돈)으로 실현손익 계산."""
        p = self.positions[code]
        basis = p.cost_basis or p.entry
        pnl = net_proceeds - basis * qty
        self.realized_today += pnl
        p.qty -= qty
        if stopped and code not in self.stopped_today:
            self.stopped_today.append(code)
        if p.qty <= 0:
            del self.positions[code]
        return pnl

    def to_dict(self) -> dict:
        d = asdict(self)
        d["positions"] = {k: v.to_dict() for k, v in self.positions.items()}
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "SleeveState":
        pos = {k: Position.from_dict(v) for k, v in (d.get("positions") or {}).items()}
        known = {k: v for k, v in d.items() if k in cls.__dataclass_fields__ and k != "positions"}
        return cls(positions=pos, **known)


@dataclass
class BotState:
    sleeves: Dict[str, SleeveState] = field(default_factory=lambda: {"KR": SleeveState("KR"), "US": SleeveState("US")})
    brief: Dict[str, dict] = field(default_factory=dict)        # 시장별 오늘 브리핑 {day, text, watch}
    last_cycle: Dict[str, dict] = field(default_factory=dict)   # 시장별 직전 Claude 판단 요약
    codex_cooldown_until: str = ""
    claude_cooldown_until: str = ""                             # 사용 한도 초과 시 이 시각까지 호출 안 함

    def save(self, path: Path) -> None:
        data = {"sleeves": {k: v.to_dict() for k, v in self.sleeves.items()}, "brief": self.brief,
                "last_cycle": self.last_cycle, "claude_cooldown_until": self.claude_cooldown_until,
                "codex_cooldown_until": self.codex_cooldown_until}
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)

    @classmethod
    def load(cls, path: Path) -> "BotState":
        if not path.exists():
            return cls()
        d = json.loads(path.read_text(encoding="utf-8"))
        st = cls()
        if "sleeves" in d:
            for k, v in d["sleeves"].items():
                st.sleeves[k] = SleeveState.from_dict(v)
            st.brief, st.last_cycle = d.get("brief", {}), d.get("last_cycle", {})
            st.claude_cooldown_until = d.get("claude_cooldown_until", "")
            st.codex_cooldown_until = d.get("codex_cooldown_until", "")
        else:                                                   # 예전 형식 (국장만)
            kr = st.sleeves["KR"]
            kr.positions = {k: Position.from_dict(v) for k, v in d.get("positions", {}).items()}
            for p in kr.positions.values():
                p.guard = "local" if not p.orders else p.guard
        return st


# ---------------------------------------------------------------- 매수 검사
@dataclass
class Quote:
    """매수 검사에 쓰는 종목 숫자 (해당 통화)."""
    price: float
    prev_close: float = 0.0
    spread_pct: Optional[float] = None
    market_cap: Optional[float] = None
    dollar_volume: Optional[float] = None       # 오늘 거래대금
    warnings: List[str] = field(default_factory=list)
    leverage: Optional[float] = None
    suspended: bool = False
    atr_pct: Optional[float] = None             # 최근 10일 하루 평균 진폭 (고가-저가)/종가
    day_high: Optional[float] = None            # 오늘 고가
    prev_high: Optional[float] = None           # 전일 고가
    vwap: Optional[float] = None                # 오늘 정규장 VWAP
    book_ratio: Optional[float] = None          # 호가 매수잔량 / 매도잔량 (상위 5호가)
    volume_ratio_3m: Optional[float] = None
    turnover_3m: float = 0.0
    atr5_pct: Optional[float] = None            # 최근 1시간 5분봉 평균 진폭 (고가-저가)/종가

    @property
    def change(self) -> Optional[float]:
        return self.price / self.prev_close - 1 if self.prev_close > 0 and self.price > 0 else None


@dataclass
class BuyPlan:
    ok: bool
    reason: str = ""
    symbol: str = ""
    market: str = "KR"
    qty: int = 0
    tp1_qty: int = 0
    limit: float = 0.0
    stop: float = 0.0
    tp1: float = 0.0
    tp2: float = 0.0
    tier: str = "normal"
    risk_amount: float = 0.0
    notional: float = 0.0
    commission: float = 0.0
    trigger: float = 0.0
    expires: Optional[datetime] = None
    notes: List[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["tier_name"] = TIER_NAMES.get(self.tier, self.tier)
        return d


def _num(x) -> Optional[float]:
    try:
        v = float(str(x).replace(",", "").replace("$", "").replace("원", ""))
        return v if v > 0 and math.isfinite(v) else None
    except (TypeError, ValueError):
        return None


def auto_tier(market: str, q: Quote, uf: USFilterConfig) -> tuple:
    """숫자로 정하는 최소 위험 등급. (등급, 이유 목록, 거절 사유 또는 '')"""
    why, tier = [], "normal"
    ch = q.change

    def bump(t, reason):
        nonlocal tier
        if TIER_ORDER.index(t) > TIER_ORDER.index(tier):
            tier = t
        why.append(reason)

    if market == "KR":
        if q.warnings:
            return tier, why, f"투자경고/위험/과열 지정 종목 ({', '.join(q.warnings)})"
        if ch is not None and ch > 0.15:
            bump("very_high", f"오늘 {ch:+.0%} 급등")
        elif ch is not None and ch > 0.08:
            bump("high", f"오늘 {ch:+.0%}")
        if q.price < 2000:
            bump("high", "2천원 미만 저가주")
        if q.spread_pct is not None and q.spread_pct > 0.005:
            bump("high", f"호가 차이 {q.spread_pct:.1%}")
        return tier, why, ""
    # 미장
    if q.price < uf.min_price:
        return tier, why, f"${uf.min_price:g} 미만 동전주"
    if q.dollar_volume is not None and q.dollar_volume < uf.min_dollar_volume:
        return tier, why, f"오늘 거래대금 ${q.dollar_volume / 1e6:.1f}M < ${uf.min_dollar_volume / 1e6:.0f}M (유동성 부족)"
    if q.spread_pct is not None and q.spread_pct > uf.max_spread_pct:
        return tier, why, f"호가 차이 {q.spread_pct:.1%} > {uf.max_spread_pct:.0%}"
    if ch is not None and ch > uf.max_change:
        return tier, why, f"오늘 {ch:+.0%} 폭등 (추격 금지)"
    if q.spread_pct is not None and q.spread_pct > uf.risky_spread_pct:
        bump("very_high", f"호가 차이 {q.spread_pct:.1%}")
    if q.market_cap:
        if q.market_cap < uf.small_cap:
            bump("very_high", f"소형주 (시총 ${q.market_cap / 1e6:.0f}M)")
        elif q.market_cap < uf.mid_cap:
            bump("high", f"중소형주 (시총 ${q.market_cap / 1e9:.1f}B)")
    if ch is not None and ch > uf.hot_change:
        bump("very_high", f"오늘 {ch:+.0%} 급등")
    elif ch is not None and ch > uf.warm_change:
        bump("high", f"오늘 {ch:+.0%}")
    if q.price < 5:
        bump("high", "$5 미만")
    if q.leverage and abs(float(q.leverage)) > 1:
        bump("high", f"레버리지 {q.leverage}배")
    return tier, why, ""


def plan_buy(req: dict, q: Quote, sleeve: SleeveState, scfg: SleeveConfig, uf: USFilterConfig,
             budget: float, cash: float, prices: Dict[str, float], fee: float = 0.0,
             entry_ok: tuple = (True, "")) -> BuyPlan:
    """Claude 의 매수 요청을 검사하고 수량·가격을 확정한다. budget = 이 시장 운용 자금(해당 통화)."""
    mk = scfg.market
    sym = str(req.get("symbol", "")).strip().upper() if mk == "US" else str(req.get("symbol", "")).strip()
    plan = BuyPlan(False, symbol=sym, market=mk)

    def no(reason):
        plan.reason = reason
        return plan

    if not sym:
        return no("종목 없음")
    if not entry_ok[0]:
        return no(entry_ok[1])
    if sym in sleeve.positions:
        return no("이미 보유 중")
    if sym in sleeve.stopped_today:
        return no("오늘 손절한 종목은 다시 사지 않음")
    if sleeve.halted:
        return no(sleeve.halted)
    day = sleeve.day_pct(prices)
    if day <= -scfg.daily_loss_limit:
        return no(f"오늘 손실 {day:+.2%} → 하루 손실 한도(-{scfg.daily_loss_limit:.0%}) 도달")
    if sleeve.active_count() >= scfg.max_positions:
        return no(f"동시 보유 {scfg.max_positions}종목 꽉 참")
    if q.price <= 0:
        return no("현재가 없음")
    if q.suspended:
        return no("거래정지")

    auto, why, reject = auto_tier(mk, q, uf)
    if reject:
        return no(reject)
    tier = max_tier(req.get("risk"), auto)
    if norm_tier(req.get("risk")) == "a_grade" and auto == "normal":
        tier = "a_grade"                                   # A급은 숫자상 위험 요소가 없을 때만 유지
    if tier != norm_tier(req.get("risk")):
        plan.notes.append(f"위험 등급 {TIER_NAMES[norm_tier(req.get('risk'))]} → {TIER_NAMES[tier]} ({', '.join(why)})")
    if mk == "US" and tier == "very_high":
        n = sum(1 for p in sleeve.positions.values() if p.risk == "very_high")
        if n >= uf.max_very_high_positions:
            return no(f"'아주 위험' 종목은 동시에 {uf.max_very_high_positions}개까지")

    # ---- 가격
    limit = _num(req.get("limit")) or q.price
    if limit > q.price * (1 + scfg.max_chase_pct):
        return no(f"지정가 {limit:g} 가 현재가 {q.price:g} 보다 {limit / q.price - 1:.1%} 높음 (추격 금지 {scfg.max_chase_pct:.1%})")
    if limit < q.price * 0.985:
        return no(f"지정가 {limit:g} 가 현재가보다 {1 - limit / q.price:.1%} 낮아 {scfg.entry_wait_sec}초 안에 체결 어려움")
    limit = floor_px(mk, limit)
    stop = _num(req.get("stop"))
    if not stop or stop >= limit:
        return no("손절가가 없거나 매수가보다 높음")
    if scfg.net_target:
        stop = floor_px(mk, stop)
        width = round((limit - stop) / limit, 10)
        if not scfg.min_stop_pct <= width <= scfg.max_stop_pct:
            return no(f"분석 손절폭 {width:.2%}이 허용 범위 밖")
    dist = round((limit - stop) / limit, 10)
    if dist > scfg.max_stop_pct:
        stop = ceil_px(mk, limit * (1 - scfg.max_stop_pct))
        plan.notes.append(f"손절폭 {dist:.2%} → {scfg.max_stop_pct:.1%} 로 좁힘")
    elif dist < scfg.min_stop_pct:
        stop = floor_px(mk, limit * (1 - scfg.min_stop_pct))
        plan.notes.append(f"손절폭 {dist:.2%} 너무 좁음 → {scfg.min_stop_pct:.1%} (잡음에 털림 방지)")
    R = limit - stop
    tp1 = _num(req.get("tp1"))
    if not tp1 or tp1 <= limit:
        tp1 = ceil_px(mk, limit * (1 + scfg.default_tp1_pct))
    elif tp1 / limit - 1 < scfg.min_tp1_pct:
        tp1 = ceil_px(mk, limit * (1 + scfg.min_tp1_pct))
        plan.notes.append(f"1차 익절 최소 +{scfg.min_tp1_pct:.1%} 로 올림 (수수료 감안)")
    if tp1 - limit < scfg.min_tp1_r * R:
        tp1 = limit + scfg.min_tp1_r * R
        plan.notes.append(f"1차 익절을 손절폭×{scfg.min_tp1_r:g} 이상으로 올림 (손익비)")
    tp1 = ceil_px(mk, tp1)
    tp2 = _num(req.get("tp2")) or 0
    min_tp2 = max(tp1, limit + scfg.min_reward_r * R)
    if tp2 < min_tp2:
        if tp2:
            plan.notes.append(f"2차 익절을 손절폭×{scfg.min_reward_r:g} 이상으로 올림")
        tp2 = min_tp2
    tp2 = ceil_px(mk, tp2)

    # ---- 수량
    mult, wcap = scfg.tiers[tier]
    risk_amt = budget * scfg.risk_per_trade * mult
    if sleeve.target_hit:
        risk_amt *= scfg.after_target_size
        plan.notes.append("오늘 목표 달성 → 수량 절반")
    room = budget * scfg.max_open_risk - sleeve.open_risk()
    held_value = sum((prices.get(c) or p.entry) * p.qty for c, p in sleeve.positions.items())
    allocation = sleeve.account_base_usd * scfg.use_pct if scfg.net_target and sleeve.account_base_usd else budget
    free = min(cash, budget - held_value, allocation * scfg.max_exposure_pct - held_value)
    loss_per_share = R
    if scfg.net_target:
        sell_factor = 1 - fee - scfg.sell_levy
        used_risk = sum(max(0, (p.cost_basis or p.entry) -
                        floor_px(mk, p.stop * (1 - scfg.stop_limit_slip)) * sell_factor) * p.qty
                        for p in sleeve.positions.values())
        room = budget * scfg.max_open_risk - used_risk
        loss_per_share = limit * (1 + fee) - floor_px(mk, stop * (1 - scfg.stop_limit_slip)) * sell_factor
    q_risk = int(risk_amt // loss_per_share)
    q_room = int(max(0.0, room) // loss_per_share)
    q_weight = int(allocation * wcap // (limit * (1 + fee) if scfg.net_target else limit))
    q_cash = int(max(0.0, free) // (limit * (1 + fee)))
    qty = min(q_risk, q_room, q_weight, q_cash)
    # 최소 금액: 너무 작게 사면 익절해도 수수료 빼면 남는 게 없음 → 최소 금액까지 올리되, 손실 한도는 1.5배까지만 허용
    min_value = max(budget * scfg.min_notional_pct, scfg.min_notional)
    if 0 < qty * limit < min_value:
        need = int(-(-min_value // limit))
        # 위험 등급으로 줄인 수량이라도, 손절됐을 때 잃는 돈이 '보통' 1회 한도 안이면 최소 금액까지 올림
        allow = max(risk_amt * scfg.min_size_risk_over, budget * scfg.risk_per_trade)
        if need * R <= allow and need <= q_cash and need * R <= max(0.0, room):
            plan.notes.append(f"최소 금액 {min_value:,.0f} 맞추려고 {qty}→{need}주 (손절 시 손실 {need * R:,.2f})")
            qty = need
        else:
            return no(f"살 수 있는 금액 {qty * limit:,.0f} 이 최소 {min_value:,.0f} 보다 작음 — 손절폭이 넓어 수량이 적음. "
                      f"수수료 빼면 남는 게 없어 안 삼 (손절을 더 가까운 근거로 잡으면 가능)")
    if qty < 1:
        what = {q_risk: "1회 손실 한도", q_room: "보유 종목 전체 손실 한도", q_weight: "종목 비중 한도",
                q_cash: "현금"}[min(q_risk, q_room, q_weight, q_cash)]
        return no(f"수량 0주 ({what} 때문에 1주도 못 삼: 1주 {limit:g}, 손절폭 {R:g})")
    if scfg.net_target:
        tp1 = tp2 = net_exit_price(limit * (1 + fee), qty, scfg.net_target,
                                   fee + scfg.sell_levy)
    plan.ok = True
    plan.commission = fee
    plan.qty, plan.tp1_qty = qty, qty if scfg.net_target else split_tp1(qty, scfg.tp1_fraction)
    plan.limit, plan.stop, plan.tp1, plan.tp2, plan.tier = limit, stop, tp1, tp2, tier
    plan.risk_amount, plan.notional = round(qty * loss_per_share, 2), round(qty * limit, 2)
    return plan


def plan_adjust(pos: Position, req: dict, price: float) -> tuple:
    """손절가는 올리기만, 2차 익절가는 현재가 위로만. ({바꿀 값}, 메모)"""
    changes, notes = {}, []
    stop = _num(req.get("stop"))
    if stop and not pos.tp1_done and pos.mode == "DAY":
        # 1차 익절 전: 작은 흔들림에 털리지 않게 손절가 유지. 손절폭(1R)만큼 오른 뒤에만 본전까지 허용
        r = pos.entry - pos.stop
        breakeven = ceil_px(pos.market, pos.entry * 1.003)
        if pos.stop >= pos.entry:
            notes.append("1차 익절 전: 이미 본전 이상이라 더 올리지 않음 (1차 익절 뒤엔 봇이 분봉 저점 따라 올림)")
            stop = None
        elif r <= 0 or price < pos.entry + r:
            notes.append(f"1차 익절 전: 손절폭만큼(+{r / pos.entry:.1%}) 오르기 전엔 손절가 유지 — 작은 흔들림에 털림 방지")
            stop = None
        elif stop > breakeven:
            notes.append("1차 익절 전엔 본전까지만 올림")
            stop = breakeven
    if stop:
        if stop <= pos.stop:
            notes.append("손절가는 올리기만 가능 (내리면 손실이 커짐)")
        elif stop >= price * 0.998:
            notes.append("손절가가 현재가와 너무 가까움/위")
        else:
            changes["stop"] = ceil_px(pos.market, stop)
    tp2 = None if pos.net_target else _num(req.get("tp2"))
    if tp2:
        if tp2 <= price * 1.002 or tp2 <= pos.entry:
            notes.append("2차 익절가는 현재가·평단보다 위여야 함")
        else:
            changes["tp2"] = ceil_px(pos.market, tp2)
            if not pos.tp1_done and changes["tp2"] < pos.tp1:
                changes.pop("tp2")
                notes.append("2차 익절가가 1차 익절가보다 낮음")
    return changes, notes


def stamp() -> str:
    return now_kst().isoformat(timespec="seconds")


def parse_stamp(s: str) -> Optional[datetime]:
    try:
        return datetime.fromisoformat(s) if s else None
    except ValueError:
        return None
