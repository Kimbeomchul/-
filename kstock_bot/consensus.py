"""Claude 와 Codex 의견 합치기 — 둘 다 같은 매매를 말할 때만 실행한다.

  BUY    둘 다 같은 종목 BUY        → 실행. 가격은 보수적으로 합침:
                                      지정가 = 낮은 쪽, 손절가 = 높은 쪽(손실 작게), 익절가 = 낮은 쪽(먼저 챙김),
                                      위험 등급 = 더 위험하다고 본 쪽 (수량 작게)
         한쪽만 BUY                  → 보류
  SELL   둘 다 SELL                  → 전량 매도
         한쪽 SELL + 다른 쪽 ADJUST  → 매도는 보류, 둘 다 동의하는 만큼만 손절가 올림 (ADJUST 쪽 손절가)
         한쪽만 SELL                 → 보류 (서버에 걸린 손절·익절은 그대로)
  ADJUST 둘 다 손절가 올리자고 함    → 둘 중 낮은 손절가까지만 올림 (둘 다 동의하는 수준)
         둘 다 2차 익절가 바꾸자고 함 → 낮은 쪽
  SWING  둘 다 SWING                 → 스윙 검사로 넘김
"""
from typing import Dict, List, Optional, Tuple

from .px import market_of
from .risk import _num, max_tier

INF = float("inf")


def _sym(s) -> str:
    s = str(s or "").strip()
    return s.upper() if s and market_of(s) == "US" else s


def _by_symbol(actions) -> Dict[str, Dict[str, dict]]:
    out: Dict[str, Dict[str, dict]] = {}
    for a in actions or []:
        if not isinstance(a, dict):
            continue
        sym, act = _sym(a.get("symbol")), str(a.get("action", "")).upper()
        if sym and act:
            out.setdefault(sym, {})[act] = a
    return out


def _lo(*xs) -> Optional[float]:
    v = [x for x in (_num(x) for x in xs) if x]
    return min(v) if v else None


def _hi(*xs) -> Optional[float]:
    v = [x for x in (_num(x) for x in xs) if x]
    return max(v) if v else None


def _why(a: dict, b: dict) -> str:
    return f"Claude: {str(a.get('reason', ''))[:120]} / Codex: {str(b.get('reason', ''))[:120]}"


def merge_buy(a: dict, b: dict) -> dict:
    out = {"action": "BUY", "symbol": _sym(a.get("symbol")), "risk": max_tier(a.get("risk"), b.get("risk")),
           "reason": _why(a, b)}
    for k, f in (("limit", _lo), ("stop", _hi), ("tp1", _lo), ("tp2", _lo)):
        v = f(a.get(k), b.get(k))
        if v:
            out[k] = v
    return out


def _stop_wish(acts: Dict[str, dict]) -> Optional[float]:
    """손절가를 어디까지 올리고 싶은지. SELL = 지금 당장(무한대)."""
    if "SELL" in acts:
        return INF
    return _num((acts.get("ADJUST") or {}).get("stop"))


def merge(claude: List[dict], codex: List[dict]) -> Tuple[List[dict], List[str]]:
    """(실행할 동작, 합의 메모)."""
    A, B = _by_symbol(claude), _by_symbol(codex)
    out, notes = [], []
    for sym in list(dict.fromkeys(list(A) + list(B))):
        a, b = A.get(sym, {}), B.get(sym, {})
        who = lambda act: "Claude" if act in a else "Codex"
        # 매수
        if "BUY" in a and "BUY" in b:
            out.append(merge_buy(a["BUY"], b["BUY"]))
            notes.append(f"BUY {sym}: 둘 다 매수 ✅")
        elif "BUY" in a or "BUY" in b:
            notes.append(f"BUY {sym}: {who('BUY')}만 매수 의견 → 보류")
        # 매도 / 손절가
        if "SELL" in a and "SELL" in b:
            out.append({"action": "SELL", "symbol": sym, "reason": _why(a["SELL"], b["SELL"])})
            notes.append(f"SELL {sym}: 둘 다 매도 ✅")
        else:
            sa, sb = _stop_wish(a), _stop_wish(b)
            adj = {"action": "ADJUST", "symbol": sym}
            if sa and sb:
                adj["stop"] = min(sa, sb)
                notes.append(f"ADJUST {sym}: 둘 다 손절가 상향 → 낮은 쪽 {adj['stop']:g} 까지만"
                             + (f" ({who('SELL')}는 매도 의견)" if ("SELL" in a or "SELL" in b) else ""))
            elif "SELL" in a or "SELL" in b:
                notes.append(f"SELL {sym}: {who('SELL')}만 매도 의견 → 보류 (손절·익절 주문 유지)")
            tp = _lo((a.get("ADJUST") or {}).get("tp2")) if "ADJUST" in a else None
            tq = _lo((b.get("ADJUST") or {}).get("tp2")) if "ADJUST" in b else None
            if tp and tq:
                adj["tp2"] = min(tp, tq)
            if len(adj) > 2:
                adj["reason"] = _why(a.get("ADJUST") or a.get("SELL") or {}, b.get("ADJUST") or b.get("SELL") or {})
                out.append(adj)
        # 스윙
        if "SWING" in a and "SWING" in b:
            out.append({"action": "SWING", "symbol": sym, "reason": _why(a["SWING"], b["SWING"])})
        elif "SWING" in a or "SWING" in b:
            notes.append(f"SWING {sym}: {who('SWING')}만 스윙 의견 → 오늘 정리")
    return out, notes


def risk_reducing_only(actions: List[dict]) -> List[dict]:
    """Codex 응답이 없을 때: 새 매매는 하지 않고 손절가 올리기만 Claude 판단대로."""
    out = []
    for a in actions or []:
        if isinstance(a, dict) and str(a.get("action", "")).upper() == "ADJUST" and _num(a.get("stop")):
            out.append({"action": "ADJUST", "symbol": _sym(a.get("symbol")), "stop": a["stop"],
                        "reason": "(Claude 단독, 손절가 상향만) " + str(a.get("reason", ""))[:150]})
    return out


# ------------------------------------------------------------------ Claude 발굴 → Codex 승인
NEEDS_REVIEW = ("BUY", "SWING", "PLAN")          # 위험을 늘리는 것만 Codex 승인. 매도·손절가 상향은 Claude 판단대로 바로


def split_for_review(actions) -> Tuple[List[dict], List[dict]]:
    """(Codex 승인이 필요한 것, Claude 판단대로 바로 하는 것)"""
    need, direct = [], []
    for a in actions or []:
        if isinstance(a, dict) and a.get("symbol"):
            (need if str(a.get("action", "")).upper() in NEEDS_REVIEW else direct).append(a)
    return need, direct


def apply_review(proposals: List[dict], reviews, proposer="Claude", reviewer="Codex") -> Tuple[List[dict], List[str]]:
    """Codex 심사 결과 반영. 승인된 매수는 Codex 가 고친 숫자와 보수적으로 합침 (손절 높은 쪽, 지정가·익절 낮은 쪽)."""
    by = {}
    for r in reviews or []:
        if isinstance(r, dict) and r.get("symbol"):
            by[(_sym(r["symbol"]), str(r.get("action") or "BUY").upper())] = r
    out, notes = [], []
    for a in proposals:
        sym, act = _sym(a.get("symbol")), str(a.get("action", "")).upper()
        r = by.get((sym, act)) or by.get((sym, "BUY" if act == "BUY" else act))
        why = str((r or {}).get("reason", ""))[:150]
        ok = bool(r) and str(r.get("approve")).lower() in ("true", "1", "yes", "승인")
        if not ok:
            notes.append(f"{act} {sym}: {reviewer} {'거절' if r else '심사 답 없음'} → 보류" + (f" ({why})" if why else ""))
            continue
        if act in ("BUY", "PLAN"):
            m = merge_buy(a, dict(a, **{k: r[k] for k in ("limit", "stop", "tp1", "tp2", "risk") if r.get(k)}))
            m["reason"] = f"{proposer}: {str(a.get('reason', ''))[:150]} / {reviewer} 승인: {why}"
            if act == "PLAN":
                m.update(action="PLAN", trigger=_hi(a.get("trigger"), r.get("trigger")) or a.get("trigger"),
                         valid_min=a.get("valid_min"))
            out.append(m)
        else:
            out.append(dict(a, reviewed_by=reviewer, reason=f"{a.get('reason', '')} / {reviewer} 승인: {why}"))
        notes.append(f"{act} {sym}: {reviewer} 승인 ✅" + (f" ({why})" if why else ""))
    return out, notes
