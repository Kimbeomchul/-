"""자금 관리: 수량 계산, 하루 손실 한도, 동시 보유 제한, 봇이 연 포지션 상태 저장."""
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict

from .config import Config
from .models import Position
from .net import now_kst


def position_size(entry: float, stop: float, cfg: Config, capital_available: float) -> int:
    """손절 시 손실이 자금의 risk_per_trade(1%)를 넘지 않게 수량을 정한다."""
    r = cfg.risk
    per_share = entry - stop
    if per_share <= 0 or entry <= 0:
        return 0
    by_risk = int(r.capital * r.risk_per_trade // per_share)
    by_weight = int(r.capital * r.max_position_weight // entry)
    by_cash = int(capital_available // entry)
    return max(0, min(by_risk, by_weight, by_cash))


@dataclass
class PortfolioState:
    day: str = field(default_factory=lambda: now_kst().date().isoformat())
    realized_today: float = 0.0
    positions: Dict[str, Position] = field(default_factory=dict)
    alerted_today: list = field(default_factory=list)   # 오늘 이미 신호를 처리한 종목 (중복 진입 방지)
    cash: float = 0.0                                    # 데모/테스트 호환용

    def new_day(self, today: str) -> None:
        if today != self.day:
            self.day = today
            self.realized_today = 0.0
            self.alerted_today = []
            for p in self.positions.values():
                if p.mode == "SWING":
                    p.swing_days += 1

    def can_enter(self, cfg: Config) -> tuple:
        if self.realized_today <= -cfg.risk.capital * cfg.risk.daily_loss_limit:
            return False, f"오늘 손실 한도(-{cfg.risk.daily_loss_limit:.0%}) 도달 → 신규 진입 중단"
        if len(self.positions) >= cfg.risk.max_positions:
            return False, f"동시 보유 {cfg.risk.max_positions}종목 꽉 참"
        return True, ""

    def record_exit(self, code: str, qty: int, net_proceeds: float) -> float:
        """실제 매도 대금(수수료·세금 뺀 돈)으로 실현손익 계산."""
        p = self.positions[code]
        basis = p.cost_basis or p.entry
        pnl = net_proceeds - basis * qty
        self.realized_today += pnl
        p.qty -= qty
        if p.qty <= 0:
            del self.positions[code]
        return pnl

    def save(self, path: Path) -> None:
        data = {"day": self.day, "realized_today": self.realized_today, "alerted_today": self.alerted_today,
                "positions": {k: v.to_dict() for k, v in self.positions.items()}}
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)

    @classmethod
    def load(cls, path: Path) -> "PortfolioState":
        if not path.exists():
            return cls()
        d = json.loads(path.read_text(encoding="utf-8"))
        return cls(day=d["day"], realized_today=d["realized_today"], alerted_today=d.get("alerted_today", []),
                   positions={k: Position(**v) for k, v in d["positions"].items()})
