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
    entry: float                   # 평균 체결가
    qty: int
    stop: float
    tp1: float
    tp2: float
    opened: str                    # ISO datetime (한국시간)
    mode: str = "DAY"              # DAY: 당일 정리 / SWING: 며칠 보유(국장) / KEEP: 원래 갖고 있던 종목을 봇이 관리(--adopt)
    tp1_done: bool = False
    swing_days: int = 0
    cost_basis: float = 0.0        # 1주당 실제 들어간 돈 (수수료 포함). 손익 계산용
    market: str = "KR"             # KR / US
    risk: str = "normal"           # normal / high / very_high
    tp1_qty: int = 0               # 1차 익절 때 팔 수량
    orders: list = field(default_factory=list)   # 서버에 걸린 조건주문(OCO) [{id, qty, tp}]
    guard: str = "server"          # server: 토스 조건주문이 손절·익절 / local: 봇이 가격 보고 직접 매도 / paper: 모의
    reason: str = ""
    last_check: str = ""           # 모의 체결: 마지막으로 분봉을 확인한 시각
    seen: list = field(default_factory=list)     # 이미 장부에 반영한 체결 주문 ID
    session: str = ""              # "" 정규장 / "day" 미장 데이마켓 / "pre" 미장 프리마켓 / "after" 국장 애프터마켓 에서 산 종목

    carry_until_day: str = ""   # 승인된 미장 마지막 거래일 (현지 날짜)
    carry_reason: str = ""
    net_target: float = 0.0
    initial_qty: int = 0
    review_scope: str = ""
    realized_net: float = 0.0
    paper_guard_since: str = ""

    @property
    def currency(self) -> str:
        return "KRW" if self.market == "KR" else "USD"

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "Position":
        known = {k: v for k, v in d.items() if k in cls.__dataclass_fields__}
        return cls(**known)


@dataclass
class Fill:
    side: str            # BUY / SELL
    code: str
    qty: int
    price: float         # 체결가
    cost: float          # 수수료+세금
    net: float           # 매수: 실제 나간 돈 / 매도: 실제 들어온 돈 (해당 통화)
    order_id: str = ""
    market: str = "KR"

    @property
    def currency(self) -> str:
        return "KRW" if self.market == "KR" else "USD"


@dataclass
class Decision:
    code: str
    action: str                    # HOLD / SELL_ALL / SELL_HALF / SWING
    price: float
    reason: str
    new_stop: Optional[float] = None
