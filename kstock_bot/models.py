from dataclasses import dataclass, field, asdict
from datetime import datetime
from typing import Optional


@dataclass
class Candle:
    ts: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float

    @property
    def value(self) -> float:
        return self.close * self.volume


@dataclass
class StockInfo:
    code: str
    name: str
    market: str = "KOSPI"          # KOSPI / KOSDAQ
    tradable: bool = True          # 관리종목·거래정지·투자경고/위험이면 False


@dataclass
class WatchItem:
    code: str
    name: str
    market: str
    score: float
    prev_close: float
    prev_high: float
    avg_volume20: float


@dataclass
class Signal:
    code: str
    name: str
    setup: str                     # "VWAP 눌림" / "전일고가 돌파"
    price: float                   # 신호 시점 현재가
    entry_low: float
    entry_high: float              # 이 가격 넘으면 추격 금지
    stop: float
    tp1: float                     # 절반 매도
    tp2: float                     # 나머지 매도
    qty: int
    reason: str
    created: datetime = field(default_factory=datetime.now)

    @property
    def risk_won(self) -> int:
        return int((self.entry_high - self.stop) * self.qty)


@dataclass
class Position:
    code: str
    name: str
    entry: float
    qty: int
    stop: float
    tp1: float
    tp2: float
    opened: str                    # ISO datetime
    mode: str = "DAY"              # DAY / SWING
    tp1_done: bool = False
    swing_days: int = 0
    cost_basis: float = 0.0        # 1주당 실제 들어간 돈 (수수료 포함). 손익 계산용

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class Decision:
    code: str
    action: str                    # HOLD / SELL_ALL / SELL_HALF / SWING
    price: float
    reason: str
    new_stop: Optional[float] = None
