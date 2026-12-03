"""메모장으로 열어보는 장부.

  잔고.txt      지금 돈이 얼마인지 (매 거래·매 시간 덮어씀)
  거래내역.txt  사고판 기록 한 줄씩 (계속 이어서 기록)
  거래내역.csv  같은 내용 엑셀용
"""
import csv
from pathlib import Path
from typing import Dict

from .broker import Fill
from .models import Position
from .net import now_kst


class Ledger:
    def __init__(self, home: Path, start_capital: int, title: str):
        self.home, self.start, self.title = home, start_capital, title
        self.txt = home / "거래내역.txt"
        self.csv = home / "거래내역.csv"
        self.balance = home / "잔고.txt"

    def record(self, f: Fill, name: str, reason: str, pnl: float = None) -> None:
        t = now_kst().strftime("%Y-%m-%d %H:%M")
        side = "매수" if f.side == "BUY" else "매도"
        line = (f"{t}  {side}  {name}({f.code})  {f.qty}주 × {f.price:,.0f}원 = {f.price * f.qty:,.0f}원"
                f"  (수수료·세금 {f.cost:,.0f}원)")
        if pnl is not None:
            line += f"  → 손익 {pnl:+,.0f}원"
        line += f"  | {reason}"
        with self.txt.open("a", encoding="utf-8") as fp:
            fp.write(line + "\n")
        new = not self.csv.exists()
        with self.csv.open("a", newline="", encoding="utf-8-sig") as fp:
            w = csv.writer(fp)
            if new:
                w.writerow(["시각", "구분", "종목코드", "종목명", "수량", "체결가", "금액", "수수료세금", "손익", "사유"])
            w.writerow([t, side, f.code, name, f.qty, round(f.price), round(f.price * f.qty), round(f.cost),
                        "" if pnl is None else round(pnl), reason])

    def stats(self) -> dict:
        """거래내역.csv 에서 누적 통계."""
        if not self.csv.exists():
            return {"sells": 0, "wins": 0, "losses": 0, "realized": 0.0, "costs": 0.0, "today": 0.0}
        today = now_kst().strftime("%Y-%m-%d")
        realized = costs = today_pnl = 0.0
        wins = losses = sells = 0
        with self.csv.open(encoding="utf-8-sig") as fp:
            for r in csv.DictReader(fp):
                costs += float(r["수수료세금"] or 0)
                if r["손익"] not in ("", None):
                    p = float(r["손익"])
                    realized += p
                    sells += 1
                    wins += p > 0
                    losses += p <= 0
                    if r["시각"].startswith(today):
                        today_pnl += p
        return {"sells": sells, "wins": wins, "losses": losses, "realized": realized, "costs": costs, "today": today_pnl}

    def write_balance(self, cash: float, positions: Dict[str, Position], prices: Dict[str, float]) -> str:
        s = self.stats()
        hold_value = sum(prices.get(c, p.entry) * p.qty for c, p in positions.items())
        total = cash + hold_value
        diff = total - self.start
        wr = f"{s['wins'] / s['sells']:.0%}" if s["sells"] else "-"
        lines = [
            f"=== {self.title} ===",
            f"업데이트      {now_kst():%Y-%m-%d %H:%M}",
            "",
            f"시작 자금     {self.start:>14,.0f}원",
            f"현금          {cash:>14,.0f}원",
            f"보유 평가     {hold_value:>14,.0f}원",
            f"총 자산       {total:>14,.0f}원   ({diff:+,.0f}원, {diff / self.start:+.2%})",
            "",
            f"실현 손익     {s['realized']:>+14,.0f}원   (오늘 {s['today']:+,.0f}원)",
            f"매도 횟수     {s['sells']}회  (이익 {s['wins']} / 손실 {s['losses']}, 승률 {wr})",
            f"수수료·세금   {s['costs']:>14,.0f}원",
            "",
            "[보유 종목]",
        ]
        if not positions:
            lines.append("  없음")
        for c, p in positions.items():
            now = prices.get(c, p.entry)
            lines.append(f"  {p.name}({c}) {p.qty}주 · 평단 {p.entry:,.0f} · 현재 {now:,.0f} ({now / p.entry - 1:+.2%})"
                         f" · 손절 {p.stop:,.0f} · 1차익절 {p.tp1:,.0f}{'(완료)' if p.tp1_done else ''}"
                         f" · 2차익절 {p.tp2:,.0f} · {'스윙' if p.mode == 'SWING' else '당일'}")
        lines += ["", "자세한 기록: 거래내역.txt (엑셀: 거래내역.csv)"]
        text = "\n".join(lines)
        self.balance.write_text(text + "\n", encoding="utf-8")
        return text
