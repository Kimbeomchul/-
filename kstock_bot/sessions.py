"""시장별 정규장 시간 (한국시간).

토스 장 운영 정보 API(국내/해외)로 오늘 열리는지, 몇 시에 열고 닫는지 확인한다.
- 휴장일(공휴일·주말)은 세션이 없음 → 그 시장은 그날 건너뜀
- 수능일처럼 개장이 늦춰지는 날도 API 시간을 그대로 따름
- 미국 서머타임(22:30~05:00) / 일반(23:30~06:00)도 API 시간을 따름
API 가 실패하면 평일 기본 시간으로 대신 계산한다.
"""
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional

from .net import KST, now_kst

# API 실패 때만 쓰는 국내 예비 휴장일
KR_HOLIDAYS = {"2026-12-25", "2026-12-31", "2027-01-01", "2027-02-08", "2027-02-09"}


@dataclass
class Session:
    market: str
    day: str            # 시장 현지 거래일 (YYYY-MM-DD)
    open: datetime      # 한국시간 (timezone 없는 datetime)
    close: datetime
    pre_open: Optional[datetime] = None      # 미장 프리마켓 시작 (끝은 정규장 시작)
    day_open: Optional[datetime] = None      # 미장 데이마켓 (토스, 한국 낮)
    day_close: Optional[datetime] = None
    after_close: Optional[datetime] = None   # 국장 애프터마켓 끝 (시작은 정규장 끝, 넥스트레이드)

    def is_open(self, now: datetime) -> bool:
        return self.open <= now < self.close

    def minutes_since_open(self, now: datetime) -> float:
        return (now - self.open).total_seconds() / 60

    def minutes_to_close(self, now: datetime) -> float:
        return (self.close - now).total_seconds() / 60


def _kst(s: str) -> datetime:
    dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    return dt.astimezone(KST).replace(tzinfo=None) if dt.tzinfo else dt


def parse_calendar(market: str, d: dict) -> List[Session]:
    out = []
    for key in ("previousBusinessDay", "today", "nextBusinessDay"):
        day = d.get(key) or {}
        src = (day.get("integrated") or {}) if market == "KR" else day
        reg = src.get("regularMarket")
        if reg and reg.get("startTime") and reg.get("endTime"):
            s = Session(market, day.get("date", ""), _kst(reg["startTime"]), _kst(reg["endTime"]))
            pre, aft, dm = src.get("preMarket") or {}, src.get("afterMarket") or {}, src.get("dayMarket") or {}
            if market == "US" and dm.get("startTime") and dm.get("endTime"):
                s.day_open, s.day_close = _kst(dm["startTime"]), _kst(dm["endTime"])
            if market == "US" and pre.get("startTime"):
                s.pre_open = _kst(pre["startTime"])
            if market == "KR" and aft.get("endTime"):
                s.after_close = _kst(aft["endTime"])
            out.append(s)
    return sorted(out, key=lambda s: s.open)


def _us_dst(d: date) -> bool:
    """미국 서머타임: 3월 둘째 일요일 ~ 11월 첫째 일요일."""
    def nth_sunday(month, n):
        first = date(d.year, month, 1)
        return first + timedelta(days=(6 - first.weekday()) % 7 + 7 * (n - 1))
    return nth_sunday(3, 2) <= d < nth_sunday(11, 1)


def fallback_sessions(market: str, now: datetime) -> List[Session]:
    out = []
    for i in range(-1, 3):
        d = (now - timedelta(hours=8 if market == "US" else 0)).date() + timedelta(days=i)
        if d.weekday() >= 5:
            continue
        if market == "KR":
            if d.isoformat() in KR_HOLIDAYS:
                continue
            base = datetime.combine(d, datetime.min.time())
            out.append(Session("KR", d.isoformat(), base.replace(hour=9), base.replace(hour=15, minute=30),
                               after_close=base.replace(hour=20)))
        else:
            h = 22 if _us_dst(d) else 23
            o = datetime.combine(d, datetime.min.time()).replace(hour=h, minute=30)
            out.append(Session("US", d.isoformat(), o, o + timedelta(hours=6, minutes=30),
                               pre_open=o - timedelta(hours=5, minutes=30),
                               day_open=o - timedelta(hours=13, minutes=30), day_close=o - timedelta(hours=6)))
    return out


def local_today(market: str, now: datetime = None) -> str:
    """시장 현지 날짜. 미국은 뉴욕 시각 기준 (한국시간 - 14시간, 서머타임 1시간 차이는 날짜 구분에 영향 없음)."""
    now = now or now_kst()
    return (now if market == "KR" else now - timedelta(hours=14)).date().isoformat()


class SessionClock:
    """시장별 '지금 열려 있는 세션 또는 다음 세션'을 알려준다. 장 운영 정보는 1시간마다 다시 받음."""

    def __init__(self, market_data=None, markets=("KR", "US")):
        self.m = market_data
        self.markets = markets
        self._cache: Dict[str, tuple] = {}
        self.source: Dict[str, str] = {}

    def _sessions(self, market: str, now: datetime) -> List[Session]:
        hit = self._cache.get(market)
        if hit and (now - hit[0]) < timedelta(hours=1) and any(s.close > now for s in hit[1]):
            return hit[1]
        sessions = None
        if self.m is not None and hasattr(self.m, "calendar"):
            try:
                sessions = parse_calendar(market, self.m.calendar(market))
                self.source[market] = "토스 장 운영 정보"
            except Exception as e:
                print(f"({market} 장 운영 정보 조회 실패 → 평일 기본 시간 사용: {e})", flush=True)
        if sessions is None:
            sessions = fallback_sessions(market, now)
            self.source[market] = "기본 시간표"
        self._cache[market] = (now, sessions)
        return sessions

    def session(self, market: str, now: datetime = None) -> Optional[Session]:
        """지금 열려 있거나 아직 안 끝난 가장 가까운 세션 (24시간 이내). 없으면 None (휴장)."""
        now = now or now_kst()
        for s in self._sessions(market, now):
            if s.close > now and s.open - now < timedelta(hours=24):
                return s
        return None

    def ext_now(self, market: str, now: datetime = None):
        """정규장 밖 거래 시간이면 ("pre" 또는 "after", 그날 세션). 미장 프리마켓 / 국장 애프터마켓만."""
        now = now or now_kst()
        for s in self._sessions(market, now):
            if market == "US" and s.day_open and s.day_close and s.day_open <= now < s.day_close:
                return "day", s
            if market == "US" and s.pre_open and s.pre_open <= now < s.open:
                return "pre", s
            if market == "KR" and s.after_close and s.close <= now < s.after_close:
                return "after", s
        return None

    def next_session(self, session: Session, now: datetime) -> Optional[Session]:
        return next((s for s in self._sessions(session.market, now) if s.open >= session.close), None)

    def open_now(self, market: str, now: datetime = None) -> Optional[Session]:
        now = now or now_kst()
        s = self.session(market, now)
        return s if s and s.is_open(now) else None
