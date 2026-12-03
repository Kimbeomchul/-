"""체결 처리.

- PaperBroker : --test 모드. 가짜돈으로 '실제 현재가'에 체결 (수수료·세금·슬리피지 반영)
- TossBroker  : 실거래 (toss.py)
"""
import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Dict, Optional

from .indicators import ceil_tick, floor_tick

FEE = 0.00015        # 매매 수수료 0.015% (토스증권 기본, 이벤트 요율은 다를 수 있음)
TAX = 0.0020         # 증권거래세 0.20% (매도 시, 2026년 기준)
SLIPPAGE = 0.001     # 모의 체결 시 불리하게 0.1% 밀려서 체결된다고 가정


@dataclass
class Fill:
    side: str            # BUY / SELL
    code: str
    qty: int
    price: float         # 체결가
    cost: float          # 수수료+세금
    net: float           # 매수: 실제 나간 돈 / 매도: 실제 들어온 돈
    order_id: str = ""


class PaperBroker:
    """가짜돈 브로커. 현금은 paper_cash.json 에 저장돼 껐다 켜도 이어짐."""
    real = False

    def __init__(self, market, home: Path, start_cash: int):
        self.m = market
        home.mkdir(parents=True, exist_ok=True)
        self.path = home / "paper_cash.json"
        if self.path.exists():
            d = json.loads(self.path.read_text(encoding="utf-8"))
            self._cash, self._hold = d["cash"], d.get("holdings", {})
        else:
            self._cash, self._hold = float(start_cash), {}
            self._save()

    def _save(self) -> None:
        self.path.write_text(json.dumps({"cash": self._cash, "holdings": self._hold}, ensure_ascii=False, indent=2),
                             encoding="utf-8")

    def cash(self) -> float:
        return self._cash

    def holdings(self) -> Dict[str, int]:
        return dict(self._hold)

    def buy(self, code: str, qty: int, limit_price: int) -> Optional[Fill]:
        now = self.m.last_price(code)
        if now <= 0 or now > limit_price:          # 그사이 추격 금지 가격을 넘었으면 안 삼
            return None
        price = min(ceil_tick(now * (1 + SLIPPAGE)), limit_price)
        qty = min(qty, int(self._cash // (price * (1 + FEE))))
        if qty <= 0:
            return None
        cost = round(price * qty * FEE)
        net = price * qty + cost
        self._cash -= net
        self._hold[code] = self._hold.get(code, 0) + qty
        self._save()
        return Fill("BUY", code, qty, price, cost, net)

    def sell(self, code: str, qty: int) -> Optional[Fill]:
        qty = min(qty, self._hold.get(code, 0))
        if qty <= 0:
            return None
        now = self.m.last_price(code)
        price = floor_tick(now * (1 - SLIPPAGE))
        cost = round(price * qty * (FEE + TAX))
        net = price * qty - cost
        self._cash += net
        self._hold[code] -= qty
        if self._hold[code] <= 0:
            del self._hold[code]
        self._save()
        return Fill("SELL", code, qty, price, cost, net)


def fill_dict(f: Fill) -> dict:
    return asdict(f)
