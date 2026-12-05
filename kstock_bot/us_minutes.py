"""국장·미장 1분봉 전달용 수집기. 계좌 데이터 없이 종목별 월간 ZIP을 만든다."""
import csv
import io
import os
import re
import tempfile
from collections import defaultdict
from datetime import datetime, time, timedelta
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

from .net import now_kst

DEFAULT_SYMBOLS = "S,ATRC,CHPT,ALVO,SNDK,AAPL,NVDA,AMD,QQQ,SPY"
KR_SYMBOLS = "005930,000660,005380,035420,035720,006400,247540,086520,069500,229200"
HEADER = ["time_kst", "open", "high", "low", "close", "volume"]


def _csv(rows):
    buf = io.StringIO(newline="")
    writer = csv.writer(buf)
    writer.writerows(rows)
    return buf.getvalue()


def collect(market, root: Path, symbols: str, days: int, now=None, *, region="us"):
    if region not in ("us", "kr"):
        raise ValueError("지원 시장: us, kr")
    codes = list(dict.fromkeys(s.strip().upper() for s in symbols.split(",")))
    pattern = r"[0-9]{6}" if region == "kr" else r"[A-Z][A-Z0-9.-]{0,11}"
    if not all(re.fullmatch(pattern, s) for s in codes):
        raise ValueError("시장에 맞는 종목코드를 쉼표로 구분해 주세요")
    now = now or now_kst()
    # 정오~정오 KST는 서머타임에도 미국 정규장 한 세션을 가르지 않는다.
    end = datetime.combine(now.date(), time(0 if region == "kr" else 12))
    if now < end:
        end -= timedelta(days=1)
    start = end - timedelta(days=days)
    cache = root / f"{region}_minutes_cache"
    dest = root / f"{region}_minutes_{start:%Y%m%d}_{end:%Y%m%d}"
    dest.mkdir(parents=True, exist_ok=True)
    for symbol in codes:
        folder = cache / symbol
        folder.mkdir(parents=True, exist_ok=True)
        months = defaultdict(list)
        for offset in range(days):
            t = start + timedelta(days=offset)
            key = t.date().isoformat()
            path = folder / (key + ".csv")
            if not path.exists():
                bars = market.session_minutes(symbol, t, t + timedelta(days=1))
                if bars:
                    rows = ([b.ts.isoformat(), b.open, b.high, b.low, b.close, b.volume] for b in bars)
                    with tempfile.NamedTemporaryFile(dir=folder, delete=False, mode="w", newline="", encoding="utf-8") as f:
                        f.write(_csv([HEADER]))
                        csv.writer(f).writerows(rows)
                    os.replace(f.name, path)
            months[key[:7]].append((key, path))
        for month, entries in months.items():
            out = dest / f"{symbol}_{month}.zip"
            with tempfile.NamedTemporaryFile(dir=dest, delete=False) as f:
                tmp = Path(f.name)
            with ZipFile(tmp, "w", ZIP_DEFLATED) as z:
                coverage = [["window_start_date_kst", "bars"]]
                for key, path in entries:
                    count = 0
                    if path.exists():
                        data = path.read_bytes()
                        count = len(data.splitlines()) - 1
                        z.writestr(key + ".csv", data)
                    coverage.append([key, count])
                z.writestr("coverage.csv", _csv(coverage))
            tmp.replace(out)
        print(f"{symbol} 수집 완료 → {dest}", flush=True)
    return dest
