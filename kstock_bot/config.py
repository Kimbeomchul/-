"""매매 규칙 설정. 숫자만 바꿔서 조절하세요."""
from dataclasses import dataclass, field


@dataclass
class RiskConfig:
    capital: int = 3_000_000            # 초기 자금 (원)
    risk_per_trade: float = 0.01        # 1회 매매 최대 손실 = 자금의 1% (3만원)
    max_positions: int = 1              # 동시 보유 최대 종목 수 (백테스트상 1종목이 손실폭 최소)
    max_position_weight: float = 0.40   # 한 종목에 자금의 최대 40%
    daily_loss_limit: float = 0.03      # 하루 -3% 도달 시 신규 진입 중단
    min_stop_pct: float = 0.015         # 손절폭 최소 1.5%
    max_stop_pct: float = 0.03          # 손절폭 최대 3%
    tp1_r: float = 1.5                  # (tp1_pct 가 0일 때만) 1차 익절 = 손절폭의 1.5배
    tp2_r: float = 2.5                  # 2차 익절 = 손절폭의 2.5배 (나머지 매도)
    tp1_pct: float = 0.015              # 1차 익절 = 진입가 +1.5% (0으로 두면 tp1_r 사용)
    tp1_fraction: float = 0.5           # 1차 익절 때 파는 비율
    after_tp1_stop: str = "breakeven"   # 1차 익절 후 남은 물량 손절: "breakeven"(본전) / "keep"(원래 손절가 유지)


@dataclass
class UniverseConfig:
    min_price: int = 2_000              # 동전주 제외
    max_price: int = 300_000            # 300만원으로 수량 확보 가능한 가격
    min_avg_value: int = 10_000_000_000 # 20일 평균 거래대금 100억 이상
    max_prev_change: float = 0.15       # 전일 +15% 넘게 오른 종목 제외 (추격 금지)
    max_extension: float = 0.15         # 20일선 대비 15% 넘게 뜬 종목 제외
    watchlist_size: int = 20            # 장전 관심종목 수


@dataclass
class TimeConfig:
    premarket_runs: tuple = ("08:00", "08:30")
    first_entry: str = "09:30"          # 장 시작 30분은 관망
    last_entry: str = "14:30"           # 이후 신규 진입 금지
    swing_decision: str = "15:00"       # 데이트레이딩 정리 vs 스윙 전환 판단
    force_exit: str = "15:15"           # 스윙 전환 안 된 종목 정리 시한
    scan_interval_min: int = 30
    market_open: str = "09:00"
    market_close: str = "15:30"


@dataclass
class SwingConfig:
    market_weak_pct: float = -0.007     # 지수 -0.7% 이하면 '장이 안 좋음'
    min_pnl_pct: float = -0.005         # 스윙 전환은 손익 -0.5% 이상인 종목만
    min_close_location: float = 0.5     # 당일 고저 범위의 상단 50% 안에서 마감 중
    stop_pct: float = 0.03              # 스윙 손절: 진입가 -3% 또는 당일 저가 중 높은 값
    max_hold_days: int = 5              # 최대 5거래일 보유


@dataclass
class Config:
    risk: RiskConfig = field(default_factory=RiskConfig)
    universe: UniverseConfig = field(default_factory=UniverseConfig)
    time: TimeConfig = field(default_factory=TimeConfig)
    swing: SwingConfig = field(default_factory=SwingConfig)
    claude_model: str = "sonnet"        # Claude 판단에 쓸 모델 (Pro 한도를 아끼려면 sonnet)
    claude_timeout: int = 120           # 이 시간 안에 답이 없으면 규칙대로 진행
