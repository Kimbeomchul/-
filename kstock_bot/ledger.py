"""메모장으로 열어보는 장부.

  잔고.txt      지금 돈이 얼마인지 (국장 원화 / 미장 달러, 매 거래마다 덮어씀)
  거래내역.txt  사고판 기록 한 줄씩 (계속 이어서 기록)
  거래내역.csv  같은 내용 엑셀용
"""
import csv
from pathlib import Path
from typing import Dict, List, Optional

from .models import Fill
from .net import now_kst
from .px import fmt, money

HEADER = ["시각", "시장", "구분", "종목코드", "종목명", "수량", "체결가", "통화", "금액", "수수료세금", "손익", "사유"]
MK_NAME = {"KR": "국장", "US": "미장"}


class Ledger:
    def __init__(self, home: Path, title: str, start: Optional[Dict[str, float]] = None):
        self.home, self.title, self.start = home, title, start or {}
        self.txt = home / "거래내역.txt"
        self.csv = home / "거래내역.csv"
        self.balance = home / "잔고.txt"
        if self.csv.exists():
            with self.csv.open(encoding="utf-8-sig") as fp:
                head = next(csv.reader(fp), [])
            if head != HEADER:                                   # 예전 형식 → 보관하고 새로 시작
                self.csv.replace(home / f"거래내역_이전형식_{now_kst():%Y%m%d%H%M}.csv")

    def record(self, f: Fill, name: str, reason: str, pnl: float = None) -> None:
        t = now_kst().strftime("%Y-%m-%d %H:%M")
        side = "매수" if f.side == "BUY" else "매도"
        cur = f.currency
        line = (f"{t}  [{MK_NAME[f.market]}] {side}  {name}({f.code})  {f.qty}주 × {fmt(f.market, f.price)}"
                f" = {money(cur, f.price * f.qty)}  (수수료·세금 {money(cur, f.cost)})")
        if pnl is not None:
            line += f"  → 손익 {money(cur, pnl, sign=True)}"
        line += f"  | {reason}"
        with self.txt.open("a", encoding="utf-8") as fp:
            fp.write(line + "\n")
        new = not self.csv.exists()
        r2 = (lambda x: round(x)) if cur == "KRW" else (lambda x: round(x, 2))
        with self.csv.open("a", newline="", encoding="utf-8-sig") as fp:
            w = csv.writer(fp)
            if new:
                w.writerow(HEADER)
            w.writerow([t, f.market, side, f.code, name, f.qty, f.price, cur, r2(f.price * f.qty), r2(f.cost),
                        "" if pnl is None else r2(pnl), reason])

    def stats(self) -> Dict[str, dict]:
        out = {m: {"sells": 0, "wins": 0, "losses": 0, "realized": 0.0, "costs": 0.0} for m in ("KR", "US")}
        if not self.csv.exists():
            return out
        with self.csv.open(encoding="utf-8-sig") as fp:
            for r in csv.DictReader(fp):
                s = out.setdefault(r.get("시장") or "KR",
                                   {"sells": 0, "wins": 0, "losses": 0, "realized": 0.0, "costs": 0.0})
                s["costs"] += float(r.get("수수료세금") or 0)
                if r.get("손익") not in ("", None):
                    p = float(r["손익"])
                    s["realized"] += p
                    s["sells"] += 1
                    s["wins"] += p > 0
                    s["losses"] += p <= 0
        return out

    def write_balance(self, sleeves: List[dict], fx: float = 0.0) -> str:
        """sleeves: [{market, cash, budget, positions, prices, day_pnl, start_budget, target_hit, halted}]"""
        st = self.stats()
        lines = [f"=== {self.title} ===", f"업데이트      {now_kst():%Y-%m-%d %H:%M}", ""]
        total_krw = 0.0
        for s in sleeves:
            mk = s["market"]
            cur = "KRW" if mk == "KR" else "USD"
            hold = sum((s["prices"].get(c) or p.entry) * p.qty for c, p in s["positions"].items())
            total = s["cash"] + hold
            total_krw += total if cur == "KRW" else total * (fx or 0)
            stt = st.get(mk, {})
            wr = f"{stt['wins'] / stt['sells']:.0%}" if stt.get("sells") else "-"
            day_pct = s["day_pnl"] / s["start_budget"] if s.get("start_budget") else 0.0
            lines += [f"[{MK_NAME[mk]} · {cur}]",
                      f"  현금          {money(cur, s['cash']):>16}",
                      f"  보유 평가     {money(cur, hold):>16}",
                      f"  합계          {money(cur, total):>16}"
                      + (f"   (시작 {money(cur, self.start[cur])} 대비 {money(cur, total - self.start[cur], True)},"
                         f" {total / self.start[cur] - 1:+.2%})" if self.start.get(cur) else ""),
                      f"  오늘 손익     {money(cur, s['day_pnl'], True):>16}   ({day_pct:+.2%}, 목표 +1%"
                      + (" 달성✅" if s.get("target_hit") else "") + ")",
                      f"  누적 실현     {money(cur, stt.get('realized', 0), True):>16}   (매도 {stt.get('sells', 0)}회,"
                      f" 승률 {wr}, 수수료·세금 {money(cur, stt.get('costs', 0))})"]
            if s.get("halted"):
                lines.append(f"  ⛔ 오늘 신규 진입 중단: {s['halted']}")
            if not s["positions"]:
                lines.append("  보유 없음")
            for c, p in s["positions"].items():
                now = s["prices"].get(c) or p.entry
                lines.append(f"  · {p.name}({c}) {p.qty}주 · 평단 {fmt(mk, p.entry)} · 현재 {fmt(mk, now)}"
                             f" ({now / p.entry - 1:+.2%}) · 손절 {fmt(mk, p.stop)} · 1차 {fmt(mk, p.tp1)}"
                             f"{'(완료)' if p.tp1_done else ''} · 2차 {fmt(mk, p.tp2)} · "
                             f"{'스윙' if p.mode == 'SWING' else '당일'} · "
                             f"{ {'server': '토스 서버 OCO', 'local': '봇 직접 감시', 'paper': '모의 OCO'}.get(p.guard, p.guard)}")
            lines.append("")
        if fx:
            lines.append(f"총 자산 (원화 환산, 1달러={fx:,.1f}원)  {total_krw:,.0f}원")
        lines += ["", "자세한 기록: 거래내역.txt (엑셀: 거래내역.csv) · 실시간 로그·AI 판단 사유: 실시간로그.txt"]
        text = "\n".join(lines)
        self.balance.write_text(text + "\n", encoding="utf-8")
        return text
