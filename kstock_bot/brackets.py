"""매수 직후 자동으로 거는 매도 주문(브래킷) 계산.

  보유 수량을 둘로 나눠서 각각 'OCO(둘 중 하나 체결되면 나머지 취소)' 매도 주문을 건다.
    A묶음 (tp1_qty주)  : 1차 익절가 지정가  ↔  손절가
    B묶음 (나머지)     : 2차 익절가 지정가  ↔  손절가
  A가 익절되면 → B를 취소하고 '2차 익절가 ↔ 본전 손절가' 로 다시 건다 (손절가 본전으로 상향).
  1주뿐이면 '1차 익절가 ↔ 손절가' 하나만 건다.
"""
from dataclasses import dataclass
from typing import List

from .models import Fill, Position
from .px import ceil_px, floor_px


@dataclass
class Exit:
    kind: str        # TP1 / TP2 / STOP / EXIT
    fill: Fill


def split_tp1(qty: int, fraction: float) -> int:
    if qty <= 1:
        return qty
    return min(qty - 1, max(1, int(qty * fraction)))


def legs(pos: Position) -> List[dict]:
    """지금 걸어야 할 OCO 묶음들 [{qty, tp, price}]."""
    if pos.qty <= 0:
        return []
    if pos.tp1_done:
        return [{"qty": pos.qty, "tp": "tp2", "price": pos.tp2}]
    if pos.qty == 1 or pos.tp1_qty <= 0 or pos.tp1_qty >= pos.qty:
        return [{"qty": pos.qty, "tp": "tp1", "price": pos.tp1}]
    return [{"qty": pos.tp1_qty, "tp": "tp1", "price": pos.tp1},
            {"qty": pos.qty - pos.tp1_qty, "tp": "tp2", "price": pos.tp2}]


def net_exit_price(unit_cost: float, qty: int, target: float, sell_rate: float) -> float:
    """USD 매수 총원가 기준. 예상 매도 비용과 센트 반올림 여유를 포함."""
    proceeds = unit_cost * (1 + target)
    return ceil_px("US", (proceeds + 0.01 / qty) / (1 - sell_rate))


def breakeven(pos: Position, buffer: float) -> float:
    """1차 익절 후 손절가: 평단 + 비용 (손절돼도 본전). 원래 손절가보다 낮아지지는 않음."""
    return max(pos.stop, ceil_px(pos.market, pos.entry * (1 + buffer)))


def stop_limit(pos: Position, slip: float) -> float:
    """손절 감시가에 닿으면 이 가격의 지정가로 매도 (감시가보다 slip 만큼 낮게 → 사실상 즉시 체결)."""
    return floor_px(pos.market, pos.stop * (1 - slip))
