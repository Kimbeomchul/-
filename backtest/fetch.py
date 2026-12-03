"""백테스트용 데이터 수집 (네이버 증권). 결과는 backtest/cache/ 에 저장해서 재사용.

- 종목: 시가총액 상위 KOSPI 250 + KOSDAQ 150 (우선주·스팩·ETF 제외)
- 일봉: fchart.stock.naver.com
- 외인/기관 순매수(수량): m.stock.naver.com trend API
- 뉴스 제목: m.stock.naver.com news API (종목당 최근 2,000건 한도)
"""
import json
import time
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pandas as pd

CACHE = Path(__file__).parent / "cache"
UA = {"User-Agent": "Mozilla/5.0"}
START_WARMUP = "20250801"


def _get(url: str, retries: int = 3) -> bytes:
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers=UA)
            return urllib.request.urlopen(req, timeout=20).read()
        except Exception:
            if i == retries - 1:
                raise
            time.sleep(1 + i)


def universe() -> pd.DataFrame:
    path = CACHE / "universe.csv"
    if path.exists():
        return pd.read_csv(path, dtype={"code": str})
    rows = []
    for market, n in (("KOSPI", 250), ("KOSDAQ", 150)):
        page = 1
        picked = 0
        while picked < n:
            d = json.loads(_get(f"https://m.stock.naver.com/api/stocks/marketValue/{market}?page={page}&pageSize=100"))
            for s in d["stocks"]:
                name = s["stockName"]
                if s["stockEndType"] != "stock" or "스팩" in name or name.endswith(("우", "우B", "우C")) or "리츠" in name:
                    continue
                if picked < n:
                    rows.append({"code": s["itemCode"], "name": name, "market": market})
                    picked += 1
            page += 1
    df = pd.DataFrame(rows)
    df.to_csv(path, index=False)
    return df


def daily(code: str) -> pd.DataFrame:
    path = CACHE / "daily" / f"{code}.csv"
    if path.exists():
        return pd.read_csv(path, parse_dates=["date"])
    raw = _get(f"https://fchart.stock.naver.com/sise.nhn?timeframe=day&count=400&requestType=0&symbol={code}")
    rows = []
    for item in ET.fromstring(raw.decode("euc-kr", "ignore")).iter("item"):
        d, o, h, l, c, v = item.get("data").split("|")
        if d >= START_WARMUP:
            rows.append((pd.Timestamp(d), float(o), float(h), float(l), float(c), float(v)))
    df = pd.DataFrame(rows, columns=["date", "open", "high", "low", "close", "volume"])
    df.to_csv(path, index=False)
    return df


def index_daily(symbol: str) -> pd.DataFrame:
    """KOSPI / KOSDAQ 지수 일봉."""
    path = CACHE / f"index_{symbol}.csv"
    if path.exists():
        return pd.read_csv(path, parse_dates=["date"])
    raw = _get(f"https://fchart.stock.naver.com/sise.nhn?timeframe=day&count=400&requestType=0&symbol={symbol}")
    rows = []
    for item in ET.fromstring(raw.decode("euc-kr", "ignore")).iter("item"):
        d, o, h, l, c, v = item.get("data").split("|")
        if d >= START_WARMUP:
            rows.append((pd.Timestamp(d), float(o), float(h), float(l), float(c)))
    df = pd.DataFrame(rows, columns=["date", "open", "high", "low", "close"])
    df.to_csv(path, index=False)
    return df


def _num(s: str) -> float:
    return float(s.replace(",", "").replace("+", "").replace("%", "") or 0)


def flows(code: str, until: str = "20251101") -> pd.DataFrame:
    path = CACHE / "flows" / f"{code}.csv"
    if path.exists():
        return pd.read_csv(path, parse_dates=["date"])
    rows, cursor = [], ""
    for _ in range(12):
        url = f"https://m.stock.naver.com/api/stock/{code}/trend?pageSize=60" + (f"&bizdate={cursor}" if cursor else "")
        data = json.loads(_get(url))
        if not data:
            break
        for r in data:
            rows.append({
                "date": pd.Timestamp(r["bizdate"]),
                "foreign": _num(r["foreignerPureBuyQuant"]),
                "organ": _num(r["organPureBuyQuant"]),
                "close": _num(r["closePrice"]),
            })
        last = data[-1]["bizdate"]
        if last <= until:
            break
        cursor = (pd.Timestamp(last) - pd.Timedelta(days=1)).strftime("%Y%m%d")
        time.sleep(0.1)
    df = pd.DataFrame(rows).drop_duplicates("date").sort_values("date")
    df.to_csv(path, index=False)
    return df


def news(code: str, since: str = "202511250000") -> pd.DataFrame:
    path = CACHE / "news" / f"{code}.csv"
    if path.exists():
        return pd.read_csv(path, dtype={"dt": str})
    rows = []
    for page in range(1, 101):
        try:
            d = json.loads(_get(f"https://m.stock.naver.com/api/news/stock/{code}?pageSize=20&page={page}"))
        except Exception:
            break
        items = [i for g in d for i in g.get("items", [])]
        if not items:
            break
        rows += [{"dt": i["datetime"], "title": i.get("titleFull") or i["title"]} for i in items]
        if items[-1]["datetime"] < since:
            break
        time.sleep(0.1)
    df = pd.DataFrame(rows, columns=["dt", "title"])
    df.to_csv(path, index=False)
    return df


def fetch_all(workers: int = 4) -> None:
    for sub in ("daily", "flows", "news"):
        (CACHE / sub).mkdir(parents=True, exist_ok=True)
    u = universe()
    print(f"종목 {len(u)}개")
    for sym in ("KOSPI", "KOSDAQ"):
        index_daily(sym)

    def job(code):
        try:
            daily(code)
            flows(code)
            return None
        except Exception as e:
            return f"{code}: {e}"

    with ThreadPoolExecutor(workers) as ex:
        errs = [e for e in ex.map(job, u["code"]) if e]
    print(f"일봉·수급 완료 (실패 {len(errs)})", errs[:5])


if __name__ == "__main__":
    fetch_all()
