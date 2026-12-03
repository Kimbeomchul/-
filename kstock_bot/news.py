"""Claude 판단에 참고로 넘길 최근 뉴스 제목 (토스 API에는 뉴스가 없어서 네이버 뉴스 제목만 사용).

시세·분봉·주문에는 쓰지 않는다. 실패하면 빈 목록을 돌려주고 판단은 그대로 진행된다.
"""
from datetime import timedelta
from typing import List

from .net import get_json, now_kst


def headlines(code: str, hours: int = 24, limit: int = 10) -> List[str]:
    try:
        d = get_json(f"https://m.stock.naver.com/api/news/stock/{code}", {"pageSize": 20, "page": 1}, retries=1)
    except Exception:
        return []
    since = (now_kst() - timedelta(hours=hours)).strftime("%Y%m%d%H%M")
    items = [i for g in d for i in g.get("items", [])]
    return [f"{i['datetime'][8:10]}:{i['datetime'][10:12]} {i.get('titleFull') or i['title']}"
            for i in items if i.get("datetime", "") >= since][:limit]
