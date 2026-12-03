"""분봉 저장기 — 나중에 '같은 날 손절·익절 중 뭐가 먼저였나'까지 정확히 백테스트하기 위한 데이터.

  python -m kstock_bot collect                 오늘 1분봉 저장 (봇이 매일 15:50에 자동 실행)
  python -m kstock_bot backfill --days 250 --top 200
                                               과거 1분봉 한꺼번에 받기 (토스 1분봉은 2022-11-23 이후 제공)
                                               200종목×250일 ≈ 3~4시간 (토스 호출 한도 때문). 밤에 돌려두세요.

저장 위치: <데이터폴더>/minute/YYYYMMDD/<종목코드>.csv  (ts,open,high,low,close,volume)
"""
import csv
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path
from typing import Iterable, List

from .models import Candle
from .net import now_kst


def _write(path: Path, candles: List[Candle]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["ts", "open", "high", "low", "close", "volume"])
        for c in candles:
            w.writerow([c.ts.strftime("%Y-%m-%d %H:%M"), c.open, c.high, c.low, c.close, int(c.volume)])


def collect_day(market, codes: Iterable[str], root: Path, day: str = None, workers: int = 4) -> int:
    day = day or now_kst().strftime("%Y%m%d")
    out_dir = root / "minute" / day

    def one(code):
        p = out_dir / f"{code}.csv"
        if p.exists():
            return 1
        try:
            rows = market.minute_raw(code, day)
        except Exception as e:
            print(f"  ({code} 분봉 실패: {e})")
            return 0
        if rows:
            _write(p, rows)
            return 1
        return 0

    with ThreadPoolExecutor(workers) as ex:
        return sum(ex.map(one, list(codes)))


def trading_days_back(n: int) -> List[str]:
    out, d = [], now_kst().date()
    while len(out) < n:
        d -= timedelta(days=1)
        if d.weekday() < 5 and d >= date(2022, 11, 23):
            out.append(d.strftime("%Y%m%d"))
    return out


def backfill(market, codes: List[str], root: Path, days: int) -> None:
    """토스 1분봉으로 과거 n거래일 저장. 이미 있는 날짜/종목은 건너뜀. 공휴일은 빈 응답이라 자동으로 빠짐."""
    if not hasattr(market, "c"):
        raise SystemExit("backfill 은 토스 API 키가 필요합니다 (네이버는 최근 1~2주 분봉만 제공)")
    dlist = trading_days_back(days)
    for i, d in enumerate(dlist, 1):
        n = collect_day(market, codes, root, d, workers=4)
        print(f"[{i}/{len(dlist)}] {d}: {n}/{len(codes)}종목 저장", flush=True)


def liquid_codes(market, codes: List[str], top: int) -> List[str]:
    """최근 20일 평균 거래대금 상위 top 종목."""
    scored = []
    for i, code in enumerate(codes, 1):
        try:
            d = market.daily_candles(code, 20)
        except Exception:
            continue
        if len(d) >= 10:
            scored.append((sum(c.value for c in d) / len(d), code))
        if i % 500 == 0:
            print(f"  거래대금 확인 {i}/{len(codes)}", flush=True)
    return [c for _, c in sorted(scored, reverse=True)[:top]]
