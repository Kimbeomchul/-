"""모의 체결 (--test).

토스 실시간 시세·분봉으로 '실제로 주문했다면' 어떻게 체결됐을지 계산한다. 실제 주문은 나가지 않는다.
- 원화(국장)와 달러(미장) 잔고를 따로 관리 (paper_cash.json, 껐다 켜도 이어짐)
- 매수: 지정가. 현재가가 지정가 이하가 될 때까지 최대 30초 기다림
- 매수 직후 '서버에 걸린 손절·익절 OCO'를 흉내낸다: 매 확인 때마다 지난 확인 이후 1분봉 고가·저가로
  익절가/손절가에 닿았는지 본다 (같은 봉에서 둘 다 닿으면 손절 먼저 = 보수적)
- 수수료·세금·슬리피지 반영
"""
import json
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .brackets import Exit, breakeven, legs
from .models import Candle, Fill, Position
from .net import now_kst
from .px import ceil_px, floor_px, market_of

# 기본 비용 (토스증권 기본 요율 기준. 실제 계좌 요율을 받을 수 있으면 그걸로 덮어씀)
FEES = {"KR": 0.00015, "US": 0.001}         # 매매 수수료: 국장 0.015%, 미장 0.1%
KR_TAX = 0.0020                              # 증권거래세 0.20% (매도)
US_SELL_FEE = 0.0000278                      # SEC 수수료 (매도, 아주 작음)
SLIPPAGE = {"KR": 0.001, "US": 0.002}        # 모의 체결은 불리하게 밀려서 체결된다고 가정
FEE, TAX = FEES["KR"], KR_TAX                # (이전 버전 호환)

__all__ = ["Fill", "PaperBroker", "FEES", "SLIPPAGE"]


class PaperBroker:
    """가짜돈 브로커. 잔고는 paper_cash.json 에 저장돼 껐다 켜도 이어짐."""
    real = False

    def __init__(self, market, home: Path, start_krw: float, start_usd: float = 0.0, sleep=time.sleep):
        self.m = market
        self.sleep = sleep
        home.mkdir(parents=True, exist_ok=True)
        self.path = home / "paper_cash.json"
        if self.path.exists():                       # 이어서: 이전 가상 잔고·보유 그대로
            d = json.loads(self.path.read_text(encoding="utf-8"))
            if "cash" in d and not isinstance(d["cash"], dict):          # 예전 형식 (원화만)
                d["cash"] = {"KRW": d["cash"], "USD": start_usd}
            self._cash = {"KRW": float(d["cash"].get("KRW", 0)), "USD": float(d["cash"].get("USD", 0))}
            self._hold = {k: int(v) for k, v in d.get("holdings", {}).items()}
            self.start = d.get("start") or {"KRW": float(start_krw), "USD": float(start_usd)}
            if not self.start.get("USD") and start_usd:                   # 예전 형식에 달러 추가
                self._cash["USD"] = self._cash.get("USD") or float(start_usd)
                self.start["USD"] = float(start_usd)
                self._save()
        else:
            self._cash, self._hold = {"KRW": float(start_krw), "USD": float(start_usd)}, {}
            self.start = dict(self._cash)
            self._save()

    def _save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"cash": self._cash, "holdings": self._hold, "start": self.start},
                                  ensure_ascii=False, indent=2),
                       encoding="utf-8")
        tmp.replace(self.path)

    def cash(self, market: str = "KR") -> float:
        return self._cash["KRW" if market == "KR" else "USD"]

    def holdings(self, market: str = None) -> Dict[str, float]:
        return {k: v for k, v in self._hold.items() if market is None or market_of(k) == market}

    def positions(self, market: str = None) -> Dict[str, dict]:
        return {k: {"qty": v, "avg": 0.0, "name": "", "price": 0.0} for k, v in self.holdings(market).items()}

    def open_conditionals(self, symbol: str = None) -> List[dict]:
        return []                                # 모의 손절·익절은 봇 상태(state.json)에만 있음

    def fee_rates(self) -> Dict[str, float]:
        return dict(FEES)

    # ------------------------------------------------------------ 주문
    def buy(self, code: str, qty: int, limit_price: float, wait_sec: int = 30) -> Optional[Fill]:
        mk = market_of(code)
        cur = "KRW" if mk == "KR" else "USD"
        waited = 0
        while True:
            now = self.m.last_price(code)
            if 0 < now <= limit_price:
                break
            if waited >= wait_sec:
                return None                      # 그사이 지정가보다 올라감 → 매수 안 함 (실거래: 미체결 취소)
            self.sleep(10)
            waited += 10
        price = min(ceil_px(mk, now * (1 + SLIPPAGE[mk])), limit_price)
        fee = FEES[mk]
        qty = min(int(qty), int(self._cash[cur] // (price * (1 + fee))))
        if qty <= 0:
            return None
        cost = price * qty * fee
        cost = round(cost) if mk == "KR" else round(cost, 2)
        net = price * qty + cost
        self._cash[cur] -= net
        self._hold[code] = self._hold.get(code, 0) + qty
        self._save()
        return Fill("BUY", code, qty, price, cost, net, "", mk)

    def _sell_at(self, code: str, qty: int, price: float) -> Optional[Fill]:
        qty = min(int(qty), self._hold.get(code, 0))
        if qty <= 0 or price <= 0:
            return None
        mk = market_of(code)
        rate = FEES[mk] + (KR_TAX if mk == "KR" else US_SELL_FEE)
        cost = price * qty * rate
        cost = round(cost) if mk == "KR" else round(cost, 2)
        net = price * qty - cost
        self._cash["KRW" if mk == "KR" else "USD"] += net
        self._hold[code] -= qty
        if self._hold[code] <= 0:
            del self._hold[code]
        self._save()
        return Fill("SELL", code, qty, price, cost, net, "", mk)

    def sell(self, code: str, qty: int, wait_sec: int = 30, limit: float = None) -> Optional[Fill]:
        """시장가 매도: 현재가에서 슬리피지만큼 불리하게. limit 이 있으면 지정가 (현재가가 그 아래면 안 팔림)."""
        mk = market_of(code)
        now = self.m.last_price(code)
        if limit:
            return self._sell_at(code, qty, max(floor_px(mk, now * (1 - SLIPPAGE[mk])), limit)) if now >= limit else None
        return self._sell_at(code, qty, floor_px(mk, now * (1 - SLIPPAGE[mk])))

    # ------------------------------------------------------------ 자동 손절·익절 흉내
    def protect(self, pos: Position, slip: float = 0.0, expire_days: int = 1) -> bool:
        pos.guard = "paper"
        pos.orders = [{"id": "paper", "qty": l["qty"], "tp": l["tp"]} for l in legs(pos)]
        pos.paper_guard_since = now_kst().isoformat(timespec="microseconds")
        if not pos.last_check:
            pos.last_check = now_kst().isoformat(timespec="seconds")
        return True

    def unprotect(self, pos: Position) -> None:
        pos.orders = []

    def _bars_since(self, pos: Position) -> List[Candle]:
        since = datetime.fromisoformat(pos.last_check) if pos.last_check else now_kst() - timedelta(minutes=2)
        gap = int((now_kst() - since).total_seconds() // 60) + 5      # 봇이 꺼져 있던 시간만큼 거슬러 확인
        try:
            bars = self.m.minutes(pos.code, max(60, min(gap, 900))) if hasattr(self.m, "minutes") else []
        except Exception:
            bars = []
        active = datetime.fromisoformat(pos.paper_guard_since or pos.opened) if (pos.paper_guard_since or pos.opened) else since
        out = [b for b in bars if b.ts >= active and since < b.ts + timedelta(minutes=1) <= now_kst()]
        if pos.market == "KR":                   # 국장 조건주문은 KRX 정규장에서만 발동
            out = [b for b in out if (9, 0) <= (b.ts.hour, b.ts.minute) < (15, 30)]
        return out

    def poll_exits(self, pos: Position, price: float, scfg=None) -> Tuple[List[Exit], bool]:
        """지난 확인 이후 가격 경로로 OCO 체결을 흉내. 미장 1분봉은 튀는 체결이 섞여 있어서 몸통(시가·종가)만 씀."""
        if not pos.orders or pos.qty <= 0:
            return [], False
        path = []
        for b in self._bars_since(pos):
            if pos.market == "US":
                path.append((max(b.open, b.close), min(b.open, b.close)))
            else:
                path.append((b.high, b.low))
        if price > 0:
            path.append((price, price))
        pos.last_check = now_kst().isoformat(timespec="seconds")
        mk = pos.market
        slip = SLIPPAGE[mk]
        out: List[Exit] = []
        stop, tp1_done, qty = pos.stop, pos.tp1_done, pos.qty
        for hi, lo in path:
            if qty <= 0:
                break
            if lo <= stop:                                     # 같은 봉이면 손절 먼저 (보수적)
                base = min(stop, price) if price > 0 else stop      # 지나간 손절은 손절가 근처, 지금 더 낮으면 지금 가격
                px = floor_px(mk, base * (1 - slip))
                f = self._sell_at(pos.code, qty, px)
                if f:
                    out.append(Exit("STOP", f))
                    qty -= f.qty
                break
            if not tp1_done and hi >= pos.tp1:
                n = qty if (qty == 1 or pos.tp1_qty <= 0 or pos.tp1_qty >= qty) else pos.tp1_qty
                f = self._sell_at(pos.code, n, pos.tp1)
                if f:
                    out.append(Exit("TP1", f))
                    qty -= f.qty
                tp1_done = True
                if scfg is not None:
                    tmp = Position(**{**pos.to_dict(), "qty": qty})
                    stop = breakeven(tmp, scfg.breakeven_buffer)
            if tp1_done and qty > 0 and hi >= pos.tp2:
                f = self._sell_at(pos.code, qty, pos.tp2)
                if f:
                    out.append(Exit("TP2", f))
                    qty -= f.qty
        return out, False
