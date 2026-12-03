"""Claude 가 쓰는 데이터 도구 (MCP 로 노출).

로컬 봇은 '요청한 종목·분봉·수급·계좌 정보를 주는 역할'만 한다. 판단은 Claude 가 한다.
모든 도구는 읽기 전용이다. 주문은 Claude 가 최종 답(JSON)으로 내면 봇이 위험 검사 후 실행한다.
check_order 는 주문 미리보기(실제 주문 아님)로, 봇이 몇 주를 어떤 가격에 살지 / 왜 거절하는지 알려준다.
"""
from typing import Any, Callable, Dict, List

from . import news
from .indicators import vwap
from .models import Candle
from .px import market_of

MK = {"type": "string", "enum": ["KR", "US"], "description": "KR=국장, US=미장"}
SYM = {"type": "string", "description": "종목코드. 국장 6자리(예: 005930), 미장 티커(예: AAPL)"}


def _obj(props: dict, required: List[str] = ()) -> dict:
    return {"type": "object", "properties": props, "required": list(required), "additionalProperties": False}


SPECS = [
    ("get_account", "운용 자금·현금·오늘 손익·하루 목표(+1%) 진행·손실 한도·보유 종목(손절/익절가 포함)·진입 가능 여부를 시장별로 보여준다.",
     _obj({})),
    ("market_overview", "시장 전체 분위기. KR: 코스피·코스닥 등락률과 외국인/기관/개인 순매수 금액. US: SPY·QQQ·IWM·DIA 등락률. 공통: 환율, 장 시간.",
     _obj({"market": MK}, ["market"])),
    ("rankings", "랭킹 상위 종목 (시장 전체 기준). type: amount=거래대금, volume=거래량, gainers=상승률, losers=하락률. "
                 "투자유의 종목은 기본 제외.",
     _obj({"market": MK, "type": {"type": "string", "enum": ["amount", "volume", "gainers", "losers"]},
           "duration": {"type": "string", "enum": ["realtime", "1d", "1w", "1mo"], "description": "gainers/losers 는 realtime 불가 (1d 사용)"},
           "count": {"type": "integer", "minimum": 1, "maximum": 50},
           "exclude_caution": {"type": "boolean"}}, ["market", "type"])),
    ("flow_rankings", "국장 오늘 외국인·기관 순매수/순매도 상위 종목 (거래액, 장중 잠정치).",
     _obj({"count": {"type": "integer", "minimum": 1, "maximum": 30}})),
    ("quotes", "현재가·전일 종가·등락률·오늘 거래대금. 여러 종목 한 번에 (최대 30).",
     _obj({"symbols": {"type": "array", "items": {"type": "string"}, "maxItems": 30}}, ["symbols"])),
    ("candles", "봉 차트. interval 1m/5m/15m 은 최근 분봉, 1d 는 일봉. rows=[시각, 시가, 고가, 저가, 종가, 거래량]. "
                "분봉에는 오늘 VWAP 도 같이 준다.",
     _obj({"symbol": SYM, "interval": {"type": "string", "enum": ["1m", "5m", "15m", "1d"]},
           "count": {"type": "integer", "minimum": 5, "maximum": 120}}, ["symbol", "interval"])),
    ("stock_info", "종목 이름·시장·종류(ETF 등)·발행주식수·시가총액·레버리지·거래정지, 국장은 투자경고/과열 지정 여부.",
     _obj({"symbol": SYM}, ["symbol"])),
    ("investor_flows", "국장 종목의 일별 외국인·기관·개인 순매수 수량 (최신순, 오늘은 잠정치).",
     _obj({"symbol": SYM, "days": {"type": "integer", "minimum": 1, "maximum": 20}}, ["symbol"])),
    ("orderbook", "호가: 매수1·매도1·호가 차이(%)·잔량 5단계. 소형주는 호가 차이를 꼭 확인.",
     _obj({"symbol": SYM}, ["symbol"])),
    ("news", "국장 종목 최근 24시간 뉴스 제목. 미장은 제공 안 함 → WebSearch 사용.",
     _obj({"symbol": SYM}, ["symbol"])),
    ("check_order", "주문 미리보기 (실제 주문 아님). 매수 요청을 봇의 위험 규칙으로 검사해서 수량·조정된 가격·위험 등급 또는 거절 사유를 돌려준다. "
                    "최종 답에 BUY 를 넣기 전에 확인하면 좋다.",
     _obj({"symbol": SYM, "limit": {"type": "number", "description": "지정가 매수가"},
           "stop": {"type": "number"}, "tp1": {"type": "number"}, "tp2": {"type": "number"},
           "risk": {"type": "string", "enum": ["normal", "high", "very_high"]}}, ["symbol", "stop"])),
]

_RANK = {"amount": "MARKET_TRADING_AMOUNT", "volume": "MARKET_TRADING_VOLUME", "gainers": "TOP_GAINERS",
         "losers": "TOP_LOSERS"}


def _rows(cs: List[Candle], daily: bool) -> List[list]:
    f = "%m-%d" if daily else "%H:%M"
    r = lambda x: round(x, 4) if x < 10 else round(x, 2)
    return [[c.ts.strftime(f), r(c.open), r(c.high), r(c.low), r(c.close), int(c.volume)] for c in cs]


def _clock_aggregate(cs: List[Candle], n: int) -> List[Candle]:
    """1분봉 → n분봉 (시계 기준 정렬: 09:00, 09:05 … / 23:30, 23:35 …)."""
    buckets: Dict = {}
    for c in cs:
        key = c.ts.replace(minute=c.ts.minute - c.ts.minute % n, second=0, microsecond=0)
        buckets.setdefault(key, []).append(c)
    return [Candle(k, b[0].open, max(x.high for x in b), min(x.low for x in b), b[-1].close, sum(x.volume for x in b))
            for k, b in sorted(buckets.items())]


class Tools:
    def __init__(self, bot):
        self.bot = bot
        self.m = bot.m
        self.handlers: Dict[str, Callable[..., Any]] = {name: getattr(self, name) for name, _, _ in SPECS}

    def specs(self) -> List[dict]:
        return [{"name": n, "description": d, "inputSchema": s,
                 "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False}}
                for n, d, s in SPECS]

    def call(self, name: str, args: dict) -> Any:
        if name not in self.handlers:
            raise ValueError(f"모르는 도구: {name}")
        return self.handlers[name](**(args or {}))

    # ------------------------------------------------------------
    def get_account(self):
        return self.bot.account_view()

    def market_overview(self, market: str):
        return self.bot.market_overview(market)

    def rankings(self, market: str, type: str, duration: str = "realtime", count: int = 20,
                 exclude_caution: bool = True):
        rows = self.m.rankings(market, _RANK[type], duration, min(int(count), 50), exclude_caution)
        names = self.m.names([r["symbol"] for r in rows]) if hasattr(self.m, "names") else {}
        for r in rows:
            r["name"] = names.get(r["symbol"], "")
        return {"market": market, "type": type, "duration": duration, "rows": rows}

    def flow_rankings(self, count: int = 15):
        d = self.m.flow_rankings(min(int(count), 30))
        syms = [s for g in d.values() for side in ("buy", "sell") for s, _ in g[side]]
        names = self.m.names(syms) if hasattr(self.m, "names") else {}
        return {who: {side: [{"symbol": s, "name": names.get(s, ""), "amount_krw": a} for s, a in g[side]]
                      for side in ("buy", "sell")} | {"at": g.get("at")} for who, g in d.items()}

    def quotes(self, symbols: List[str]):
        return self.bot.quotes(symbols[:30])

    def candles(self, symbol: str, interval: str, count: int = 60):
        count = max(5, min(int(count), 120))
        if interval == "1d":
            cs = self.m.daily(symbol, count) if hasattr(self.m, "daily") else self.m.daily_candles(symbol, count)
            return {"symbol": symbol, "interval": "1d", "rows": _rows(cs, True)}
        n = {"1m": 1, "5m": 5, "15m": 15}[interval]
        raw = self.m.minutes(symbol, min(400, count * n))
        cs = raw if n == 1 else _clock_aggregate(raw, n)
        today = [c for c in raw if c.ts.date() == raw[-1].ts.date()] if raw else []
        if market_of(symbol) == "KR":
            today = [c for c in today if (9, 0) <= (c.ts.hour, c.ts.minute) < (15, 30)]
        return {"symbol": symbol, "interval": interval, "time": "한국시간, 봉 시작 시각",
                "vwap_today": round(vwap(today), 4) if today else None, "rows": _rows(cs[-count:], False)}

    def stock_info(self, symbol: str):
        info = dict(self.m.stock_info([symbol]).get(symbol, {}))
        info.pop("_day", None)
        q = self.bot.quote_facts(symbol)
        info["price"] = q.price
        info["market_cap"] = round(q.market_cap) if q.market_cap else None
        if market_of(symbol) == "KR":
            try:
                info["warnings"] = self.m.warnings(symbol)
            except Exception as e:
                info["warnings"] = f"조회 실패: {e}"
        return info

    def investor_flows(self, symbol: str, days: int = 5):
        if market_of(symbol) != "KR":
            return {"error": "미장 종목은 투자자별 수급 데이터가 없음"}
        return {"symbol": symbol, "unit": "주(순매수 수량, +매수 -매도)", "rows": self.m.flows(symbol, min(int(days), 20))}

    def orderbook(self, symbol: str):
        return {"symbol": symbol, **self.m.orderbook(symbol)}

    def news(self, symbol: str):
        if market_of(symbol) != "KR":
            return {"note": "토스 API에는 미국 뉴스가 없음. WebSearch 로 '<티커> stock news today' 를 검색하세요 "
                            "(유상증자/offering, 공시, 실적, FDA 등 확인)."}
        return {"symbol": symbol, "headlines_24h": news.headlines(symbol)}

    def check_order(self, symbol: str, stop: float, limit: float = None, tp1: float = None, tp2: float = None,
                    risk: str = "normal"):
        plan = self.bot.plan_buy({"symbol": symbol, "limit": limit, "stop": stop, "tp1": tp1, "tp2": tp2,
                                  "risk": risk})
        return plan.to_dict()
