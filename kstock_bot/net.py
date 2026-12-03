"""시간(KST)과 HTTP 공통 함수. 외부 패키지 없이 표준 라이브러리만 사용."""
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

KST = timezone(timedelta(hours=9))   # 한국은 서머타임이 없어서 고정 오프셋으로 충분
UA = {"User-Agent": "Mozilla/5.0 (kstock-bot)"}


def now_kst() -> datetime:
    """PC 시간대 설정과 상관없이 한국 시간 (timezone 정보 없는 datetime)."""
    return datetime.now(KST).replace(tzinfo=None)


class HttpError(RuntimeError):
    def __init__(self, status: int, body: str, url: str):
        super().__init__(f"HTTP {status} {url}: {body[:300]}")
        self.status, self.body, self.url = status, body, url


def request(url: str, method: str = "GET", headers: dict = None, data: bytes = None,
            timeout: float = 15, retries: int = 3) -> bytes:
    h = dict(UA)
    h.update(headers or {})
    last = None
    for i in range(retries):
        try:
            req = urllib.request.Request(url, data=data, headers=h, method=method)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")
            if e.code == 429:
                wait = float(e.headers.get("Retry-After") or 1)
                time.sleep(min(wait, 10))
                last = HttpError(e.code, body, url)
                continue
            if 500 <= e.code < 600 and i < retries - 1:
                time.sleep(1 + i)
                last = HttpError(e.code, body, url)
                continue
            raise HttpError(e.code, body, url) from None
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            last = e
            time.sleep(1 + i)
    raise last


def get_json(url: str, params: dict = None, headers: dict = None, **kw):
    if params:
        url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
    return json.loads(request(url, headers=headers, **kw))


def num(s) -> float:
    """'+1,234' / '12.5%' / None → float"""
    if s is None:
        return 0.0
    if isinstance(s, (int, float)):
        return float(s)
    s = str(s).replace(",", "").replace("+", "").replace("%", "").strip()
    return float(s) if s not in ("", "-", "N/A") else 0.0
