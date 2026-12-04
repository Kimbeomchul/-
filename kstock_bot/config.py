"""매매 설정. 숫자만 바꿔서 조절하세요.

자금은 금액을 박아두지 않습니다. 실거래는 계좌의 **원화 잔고 → 국장**, **달러 잔고 → 미장** 으로 쓰고,
진입 금액·손실 한도·하루 목표는 모두 그 시점 잔고의 % 로 계산합니다.
(모의투자 --test 는 시작 가상 잔고만 아래 PaperConfig 에서 정함)
"""
from dataclasses import dataclass, field, replace
from typing import Optional


@dataclass
class SleeveConfig:
    """시장 하나(국장 또는 미장)에 대한 자금·위험 규칙."""
    market: str = "KR"
    use_pct: float = 1.0                  # 이 통화 잔고 중 봇이 쓸 비율 (1.0 = 전부, 0.5 = 절반만)
    risk_per_trade: float = 0.01          # 1회 최대 손실 = 운용 자금의 1% ('보통' 위험 등급 기준)
    max_positions: Optional[int] = 4      # None이면 비중·위험 예산으로만 수량 제한
    max_open_risk: float = 0.025          # 보유 중인 모든 종목이 동시에 손절돼도 운용 자금의 2.5% 이내
    daily_loss_limit: float = 0.02        # (오늘 시작 자금 대비) -2% 도달 → 그날 신규 진입 중단 (손실 최소화)
    daily_target: float = 0.02            # 하루 목표 +2% (전체 시드 = 원화+달러 합산 기준)
    target_floor: float = 0.01            # 목표 달성 후 전체 손익이 +1%까지 밀리면 그날 신규 진입 중단 (번 돈 지키기)
    after_target_size: float = 0.5        # 목표 달성 후 추가 진입은 수량 절반
    min_stop_pct: float = 0.012           # 손절폭 최소
    max_stop_pct: float = 0.035           # 손절폭 최대 (넘으면 이 값으로 좁힘)
    min_tp1_pct: float = 0.012            # 1차 익절은 최소 이만큼 위 (수수료 넘는 수익)
    default_tp1_pct: float = 0.015        # Claude가 1차 익절가를 안 주면 +1.5%
    tp1_fraction: float = 0.34            # 1차 익절 때 1/3 만 팔고 2/3 는 따라 올리는 손절로 길게 (이익은 크게)
    min_reward_r: float = 3.0             # 2차 익절은 최소 손절폭 × 3 위 (그 사이는 따라 올리는 손절이 지킴)
    max_chase_pct: float = 0.01           # 지정가가 현재가보다 1% 넘게 높으면 추격으로 보고 거절
    stop_limit_slip: float = 0.01         # 서버 손절 주문: 감시가 닿으면 감시가 -1% 지정가로 매도 (사실상 즉시 체결)
    breakeven_buffer: float = 0.003       # 1차 익절 후 손절가 = 평단 +0.3% (수수료·세금 포함 본전)
    entry_wait_sec: int = 30              # 지정가 매수 대기 시간 (안 되면 취소)
    min_notional_pct: float = 0.12        # 한 번 살 때 최소 금액 = 운용 자금의 12% (너무 작으면 수수료 빼면 남는 게 없음)
    min_notional: float = 200_000         # ...그리고 최소 20만원 (미장 $150)
    min_size_risk_over: float = 1.5       # 최소 금액을 맞추느라 손실 한도를 넘는 건 1.5배까지만 (넘으면 매수 안 함)
    vol_max_stop_pct: float = 0.06        # 변동성 큰 종목(5분봉 진폭 큼)은 손절폭 상한을 여기까지 넓힘 — 대신 수량이 줄어 잃는 돈은 같음
    vol_stop_mult: float = 3.0            # 손절폭 상한 = max(기본 상한, 5분봉 평균 진폭 × 3), 단 vol_max_stop_pct 까지
    net_target: float = 0.0              # 체결 원가 대비 전량 익절 목표
    max_exposure_pct: float = 1.0        # 이 시장에서 봇이 관리하는 총 보유 비중 상한
    sell_levy: float = 0.0               # 예상 매도 부과금 비율
    min_tp1_r: float = 1.0                # 1차 익절은 최소 손절폭의 1배 위 (4% 걸고 1.5% 먹는 구조 금지)
    big_cap: float = 20e12                # 이 시총 넘는 대형주는 큰 재료(±3%) 없으면 후보 뒤로 (국장 20조)
    min_amount: float = 30e9              # 후보 최소 오늘 거래대금 (국장 300억) — 못 파는 종목 거름
    small_cap: float = 1e12               # 이 시총 밑 + 오늘 +5% 넘는 급등주는 최소 '위험' 등급 (소액, 국장 1조)
    min_atr_pct: float = 0.02             # 최근 10일 하루 평균 진폭이 2% 안 되는 종목(SPY·삼성전자 같은)은 단타에 안 맞아 거절
    issue_move_pct: float = 0.03          # ...단, 오늘 ±3% 넘게 움직이면 '큰 이슈'로 보고 허용
    # 위험 등급별 (손실 한도 배수, 한 종목 최대 비중)
    tiers: dict = field(default_factory=lambda: {
        "a_grade": (1.5, 0.40),           # A급 자리 (분봉 신호·조건부 계획 + Codex 승인 + 장 분위기 정상 + 국장은 수급) 만
        "normal": (1.0, 0.40),
        "high": (0.5, 0.25),
        "very_high": (0.25, 0.15),
    })

    def has_slot(self, held_count: int) -> bool:
        return self.max_positions is None or held_count < self.max_positions


def kr_sleeve() -> SleeveConfig:
    return SleeveConfig(market="KR")


def us_sleeve() -> SleeveConfig:
    # 미장: 수수료(왕복 약 0.2%)와 호가 차이가 커서 1차 익절을 더 멀리, 손절폭도 넓게 허용 (대신 수량이 줄어듦)
    return SleeveConfig(
        market="US", max_positions=4,
        min_stop_pct=0.02, max_stop_pct=0.07,
        min_tp1_pct=0.02, default_tp1_pct=0.025,
        max_chase_pct=0.012, stop_limit_slip=0.02, breakeven_buffer=0.004,
        vol_max_stop_pct=0.10, big_cap=300e9, min_amount=20e6, small_cap=2e9, min_notional=150,
    )


@dataclass
class PaperConfig:
    """모의투자(--test) 시작 가상 잔고. 실거래에는 쓰지 않음 (실거래는 실제 원화·달러 잔고)."""
    krw: int = 2_000_000                  # 원화 → 국장
    usd_in_krw: int = 1_000_000           # 이 금액만큼을 처음 실행할 때 환율로 달러로 바꿔서 시작 → 미장


@dataclass
class USFilterConfig:
    """미장 소형 급등주 안전장치. 조건을 넘는 종목은 거절하거나 '아주 위험' 등급(소액)으로 강제."""
    min_price: float = 2.0                # $2 미만 동전주 거절
    min_dollar_volume: float = 5_000_000  # 오늘 거래대금 $5M 미만 거절 (못 팔고 갇힘)
    max_spread_pct: float = 0.01          # 호가 차이 1% 넘으면 거절
    risky_spread_pct: float = 0.004       # 0.4% 넘으면 '아주 위험'
    small_cap: float = 300_000_000        # 시가총액 $3억 미만 = 소형주 → '아주 위험'
    mid_cap: float = 2_000_000_000        # $20억 미만 → 최소 '위험'
    hot_change: float = 0.40              # 오늘 +40% 넘게 오른 종목 → '아주 위험'
    warm_change: float = 0.15             # +15% 넘으면 최소 '위험'
    max_change: float = 1.50              # +150% 넘게 폭등한 종목은 거절
    max_very_high_positions: int = 1      # '아주 위험' 종목은 동시에 1개까지
    no_entry_first_min: int = 15          # 정규장 시작 후 15분은 진입 금지 (갭 출렁임)
    last_entry_before_close_min: int = 60 # 마감 60분 전부터 신규 진입 금지
    exit_before_close_min: int = 10       # 마감 10분 전: 수익 중인 종목은 정리, 손실 중인 종목은 손해 보고 팔지 않고 다음 날로
    closing_review_before_min: int = 30   # 마감 30분 전 Claude 마감 판단 (보유 종목 정리 vs 다음 날로)


@dataclass
class KRTimeConfig:
    first_entry: str = "09:15"            # 시초가 출렁임 회피
    last_entry: str = "14:30"
    closing_review: str = "15:00"         # 남은 종목 정리 vs 스윙 판단
    force_exit: str = "15:15"             # 스윙 아닌 종목 정리 시한


@dataclass
class ClaudeConfig:
    # 매 주기 판단: 하루 수십 번 호출되므로 Pro 사용 한도를 덜 쓰고 빠른 Sonnet
    cycle_model: str = "sonnet"
    cycle_effort: str = "medium"
    # 장 시작 전 브리핑(시장당 하루 1번): 깊게 생각하는 Opus. 실패하면 Sonnet 으로 다시 시도
    brief_model: str = "opus"
    brief_effort: str = "high"
    fallback_model: str = "sonnet"
    interval_min: int = 15                # 판단 주기 (분)
    cycle_timeout: int = 300              # 이 시간 안에 답이 없으면 이번 주기는 건너뜀
    quick_timeout: int = 150              # 분봉 신호 빠른 판단 (Claude·Codex 각각)
    brief_timeout: int = 480
    brief_before_open_min: int = 20       # 장 시작 20분 전 브리핑
    web_search: bool = True               # 미장 뉴스는 WebSearch 로 확인 (토스 API에 뉴스 없음)


@dataclass
class CodexConfig:
    """Codex CLI 설정. 기본 초단타는 주 판단, runner는 매수안 심사에 사용한다."""
    primary: bool = False                 # 기본 초단타에서는 Codex 주 판단, Claude 보조 심사
    enabled: bool = True                  # 설치돼 있으면 사용 (--no-codex 로 끔)
    model: str = ""                       # 빈 값 = Codex 기본 모델 (ChatGPT 플랜 기본값)
    effort: str = "medium"                # model_reasoning_effort
    service_tier: str = ""                # Codex CLI 서비스 등급 (priority = Fast)
    timeout: int = 300
    web_search: bool = True               # codex --search


@dataclass
class ExtConfig:
    """정규장 밖 매매: 미장 프리마켓(한국 저녁) · 국장 애프터마켓(넥스트레이드 15:30~20:00).
    거래가 적고 호가가 넓어서 위험 → 동시에 1종목, '아주 위험' 크기(1회 손실 1/4), 지정가만, 분석은 Opus 로 깊게."""
    us_daymarket: bool = True             # 미장 데이마켓 (토스, 한국 낮): 프리장·정규장에 오를 종목 미리 사기
    us_premarket: bool = True
    kr_aftermarket: bool = True
    interval_min: int = 15                # 정기 판단 주기 (그 사이엔 분봉 스캐너 신호로 바로 판단)
    model: str = "sonnet"                 # 빠르게: Sonnet (깊게 하려면 "opus" / "high")
    effort: str = "medium"
    codex_effort: str = "medium"
    timeout: int = 300
    max_positions: int = 1                # 확장 세션에서는 한 번에 한 종목만
    max_entries: int = 3                  # 한 세션에 최대 3번 진입 (익절하면 다음 종목)
    day_first_min: int = 30               # 데이마켓 시작 후 30분은 진입 안 함
    day_stop_before_end_min: int = 15     # 데이마켓 끝나기 15분 전부터 진입 안 함
    day_max_spread_pct: float = 0.015     # 데이마켓 호가 차이 1.5% 넘으면 거절 (거래대금은 전날 정규장 기준 $5M)
    us_first_min: int = 60                # 프리마켓 시작 후 60분은 진입 안 함 (거래가 너무 적음)
    us_stop_before_open_min: int = 15     # 정규장 시작 15분 전부터 프리마켓 진입 안 함
    us_min_dollar_volume: float = 1_000_000   # 프리마켓 거래대금 $1M 미만 거절
    us_max_spread_pct: float = 0.008      # 프리마켓 호가 차이 0.8% 넘으면 거절
    kr_first_min: int = 15                # 애프터마켓 15:45 부터
    kr_last_entry_before_end_min: int = 60    # 19:00 이후 진입 안 함
    kr_exit_before_end_min: int = 15      # 19:45 애프터 포지션 정리 (오버나이트 안 함)
    sell_slip: float = 0.015              # 정규장 밖 매도는 시장가가 안 돼서 현재가 -1.5% 지정가로


@dataclass
class ScanConfig:
    """분봉 스캐너: AI 없이 1분마다 후보 종목 1분봉을 훑어 '지금 움직이는' 종목이 보이면 바로 Claude 에게 빠른 판단."""
    enabled: bool = True
    every_sec: int = 60
    top: int = 30                         # 후보 상위 몇 종목의 분봉을 볼지
    vol_mult: float = 2.5                 # 최근 3분 거래량이 직전 20분 평균의 몇 배 이상
    max_jump: float = 0.04                # 최근 3분에 이미 4% 넘게 뛰었으면 추격 안 함
    min_gap_min: int = 3                  # 신호 판단 사이 최소 간격 (시장별)
    max_per_hour: int = 10                # 시간당 최대 신호 판단 (Pro 사용 한도 보호)
    symbol_cooldown_min: int = 20         # 같은 종목 신호는 20분에 한 번만
    plan_vol_mult: float = 1.5            # 조건부 계획: 돌파 순간 최근 3분 거래량이 직전 20분 평균의 몇 배 이상
    plan_max_over_limit: float = 0.005    # 이미 계획 지정가보다 0.5% 넘게 올라갔으면 놓친 것 (추격 안 함)
    plan_max: int = 5


@dataclass
class GuardConfig:
    """승률 보강: 따라 올리는 손절 · 장 분위기 · 연속 손절 쿨다운 · 일정 · 진입 확인."""
    trail: bool = True                    # 1차 익절 후 손절가를 최근 분봉 저점 따라 계속 올림
    trail_bars: int = 5                   # 최근 5개 1분봉(완성된 봉) 저점 바로 아래
    trail_min_step: float = 0.003         # 0.3% 이상 올라갈 때만 다시 걸기 (주문 너무 자주 바꾸지 않게)
    trail_gap: float = 0.004              # 현재가와 최소 0.4% 간격 (너무 바짝 붙이면 흔들기에 털림)
    regime: bool = True                   # 장 분위기 필터 (유동적: 요즘 지수가 평소 하루에 얼마나 움직이는지 기준)
    weak_sigma: float = 1.0               # 오늘 하락이 최근 20일 평균 하루 변동폭의 1배 이상 → 수량 절반
    bad_sigma: float = 2.0                # 2배 이상 → 신규 매수 중단 (예: 평소 ±2.5% 움직이는 장이면 -5% 에서 중단)
    rebound_ratio: float = 0.5            # 장중 저점에서 하락폭의 절반 넘게 되돌렸으면 한 단계 완화 (미장 QQQ·SPY 분봉 기준)
    weak_index: float = -0.01             # (지수 과거 데이터를 못 받을 때만) -1% 이하 → 수량 절반
    bad_index: float = -0.02              # (지수 과거 데이터를 못 받을 때만) -2% 이하 → 신규 매수 중단
    us_index: tuple = ("QQQ", "SPY")
    loss_streak: int = 2                  # 연속 손절 2번이면
    cooldown_min: int = 45                # 45분 쉼 (그 뒤 다시 2% 목표로)
    max_entries_per_day: int = 12         # 시장별 하루 최대 매수 횟수
    event_block_min: int = 20             # 경제지표·금리 발표 전후 20분 신규 매수 금지 (브리핑에서 Claude 가 일정 확인)
    vwap_check: bool = True               # 정규장: VWAP 보다 0.3% 넘게 아래면 매수 안 함 (약세)
    vwap_tol: float = 0.003
    resistance_ratio: float = 0.4         # 1차 익절까지 거리의 40% 안에 당일·전일 고점(저항)이 있으면 매수 안 함


@dataclass
class SwingConfig:
    min_pnl_pct: float = -0.005           # 스윙(국장만)은 손익 -0.5% 이상인 종목만
    min_close_location: float = 0.5       # 당일 고저 범위의 상단 50% 안
    stop_pct: float = 0.03                # 스윙 손절: 진입가 -3% 또는 당일 저가 중 높은 값
    max_hold_days: int = 5
    market_weak_pct: float = -0.007       # (규칙 엔진용) 지수 -0.7% 이하면 '장이 약함'


# ---- 아래는 규칙 엔진(strategy.py)·백테스트용. 봇 실매매 규칙은 위 SleeveConfig 가 우선합니다.
@dataclass
class RiskConfig:
    capital: int = 3_000_000
    risk_per_trade: float = 0.01
    max_positions: int = 1
    max_position_weight: float = 0.40
    daily_loss_limit: float = 0.03
    min_stop_pct: float = 0.015
    max_stop_pct: float = 0.03
    tp1_r: float = 1.5
    tp2_r: float = 2.5
    tp1_pct: float = 0.015
    tp1_fraction: float = 0.5
    after_tp1_stop: str = "breakeven"


@dataclass
class UniverseConfig:
    min_price: int = 2_000
    max_price: int = 300_000
    min_avg_value: int = 10_000_000_000
    max_prev_change: float = 0.15
    max_extension: float = 0.15
    watchlist_size: int = 20


def apply_scalp(cfg: "Config") -> "Config":
    """초단타 모드: 변동성 큰 종목 여러 개를 소액씩, 짧게 (5~30분). 실행할 때 기본으로 켜짐 (--runner 로 끔).

    '제한 없이'가 아니라 '종목 수는 넉넉히, 대신 동시에 다 틀려도 잃는 돈은 묶어둠':
      - 동시 보유 6종목, 종목당 손실은 잔고의 1% (보통), 한 번에 최소 잔고의 12%·20만원어치 (너무 작으면 수수료에 먹힘)
      - 보유 종목 전체가 한꺼번에 손절돼도 4% 이내, 하루 -2% 면 신규 중단 (변동성 큰 종목은 같이 빠지는 날이 있음)
      - 1R 에서 절반 익절, 2차 익절 2R, 1차 익절 뒤 손절가를 최근 3개 1분봉 저점 따라 바짝
      - 분봉 스캐너 30초마다, 신호 기준 완화, 조건부 계획 최대 8개
    """
    for s in (cfg.kr, cfg.us):
        s.max_positions, s.max_open_risk, s.risk_per_trade = 6, 0.04, 0.01
        s.tp1_fraction, s.min_reward_r, s.min_tp1_r = 0.5, 2.0, 1.0
        s.tiers = {"a_grade": (1.5, 0.35), "normal": (1.0, 0.30), "high": (0.6, 0.20), "very_high": (0.4, 0.15)}
    us = cfg.us
    us.net_target, us.max_exposure_pct, us.sell_levy = 0.02, 0.50, 0.0000278
    us.max_positions, us.risk_per_trade, us.max_open_risk = None, 0.005, 0.0075
    us.min_notional = us.min_notional_pct = 0.0
    us.tiers = {"a_grade": (1.2, 0.35), "normal": (1.0, 0.30), "high": (0.6, 0.15), "very_high": (0.3, 0.08)}
    us.entry_wait_sec = 5
    cfg.codex.primary = True
    cfg.codex.model, cfg.codex.effort = "gpt-6.2-astra", "medium"
    cfg.codex.service_tier = "priority"
    cfg.us.min_stop_pct = 0.01
    cfg.us_cycle_min = 5
    g = cfg.guard
    g.trail_bars, g.trail_min_step, g.trail_gap = 3, 0.002, 0.003
    g.max_entries_per_day, g.loss_streak, g.cooldown_min = 30, 3, 30
    sc = cfg.scan
    sc.every_sec, sc.vol_mult, sc.max_per_hour, sc.min_gap_min = 30, 2.0, 20, 2
    sc.symbol_cooldown_min, sc.plan_vol_mult, sc.plan_max = 10, 1.3, 8
    cfg.us_scan = replace(sc, every_sec=15, min_gap_min=1, symbol_cooldown_min=5, max_per_hour=30)
    cfg.ext.max_positions, cfg.ext.max_entries = 2, 5
    cfg.strategy = "scalp"
    return cfg


@dataclass
class Config:
    strategy: str = "runner"              # runner: 이익 길게 / scalp: 초단타 (apply_scalp)
    kr: SleeveConfig = field(default_factory=kr_sleeve)
    us: SleeveConfig = field(default_factory=us_sleeve)
    us_filter: USFilterConfig = field(default_factory=USFilterConfig)
    paper: PaperConfig = field(default_factory=PaperConfig)
    kr_time: KRTimeConfig = field(default_factory=KRTimeConfig)
    claude: ClaudeConfig = field(default_factory=ClaudeConfig)
    codex: CodexConfig = field(default_factory=CodexConfig)
    swing: SwingConfig = field(default_factory=SwingConfig)
    ext: ExtConfig = field(default_factory=ExtConfig)
    scan: ScanConfig = field(default_factory=ScanConfig)
    guard: GuardConfig = field(default_factory=GuardConfig)
    markets: tuple = ("KR", "US")
    # 규칙 엔진·백테스트용
    risk: RiskConfig = field(default_factory=RiskConfig)
    universe: UniverseConfig = field(default_factory=UniverseConfig)

    us_scan: ScanConfig = None
    us_cycle_min: int = 0

    def scanner(self, market: str):
        return self.us_scan if market == "US" and self.us_scan else self.scan

    def sleeve(self, market: str) -> SleeveConfig:
        return self.kr if market == "KR" else self.us
