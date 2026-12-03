"""실시간 로그 — 메모장으로 여는 텍스트 파일 하나에 봇이 하는 일과 Claude·Codex 판단 사유를 바로바로 적는다.

  <기록 폴더>/실시간로그.txt                      오늘 기록 (새 내용은 맨 아래에 즉시 추가)
  <기록 폴더>/로그/실시간로그_YYYY-MM-DD.txt       지난 날 기록 (매일 07:30 에 넘김 — 미장이 새벽에 끝나서)

메모장은 '연 순간'의 내용만 보여준다 → 다시 열면 최신 내용.
계속 흘러가는 화면으로 보려면 다른 창에서:  python -m kstock_bot log  (모의투자는 --test)
"""
import re
import threading
import time
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Callable, Dict, List, Optional

from .net import now_kst
from .px import fmt
from .risk import TIER_NAMES, norm_tier

FILE = "실시간로그.txt"
ROLL_AT = timedelta(hours=7, minutes=30)
_LOCKS: Dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


def log_day(t: datetime) -> date:
    """07:30 전이면 전날 기록 (미장 새벽 마감까지 같은 날 파일에)."""
    return (t - ROLL_AT).date()


def _lock(path: Path) -> threading.Lock:
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(str(path), threading.Lock())


class LiveLog:
    def __init__(self, home: Path, title: str = "", echo: bool = True):
        self.home, self.title, self.echo = home, title, echo
        self.path = home / FILE
        self._day: Optional[date] = None
        self.last: Optional[datetime] = None

    def write(self, text: str) -> None:
        t = now_kst()
        self.last = t
        lines = str(text).rstrip().split("\n")
        entry = f"[{t:%m-%d %H:%M:%S}] {lines[0]}" + "".join(f"\n    {ln}" for ln in lines[1:]) + "\n\n"
        with _lock(self.path):
            self._roll(t)
            new = not self.path.exists()
            # 메모장에서 바로 열 수 있게 UTF-8 (처음 만들 때 BOM → 옛날 메모장도 한글·이모지 안 깨짐)
            with self.path.open("a", encoding="utf-8-sig" if new else "utf-8") as f:
                if new:
                    f.write(self._header(log_day(t)))
                f.write(entry)
                f.flush()
        if self.echo:
            print("\n" + entry.rstrip(), flush=True)

    def _header(self, day: date) -> str:
        title = f" · {self.title}" if self.title else ""
        return (f"===== 주식 봇 실시간 로그 {day}{title} =====\n"
                "새 내용은 맨 아래에 계속 추가됩니다. 메모장은 다시 열면 최신 내용이 보입니다.\n"
                "흘러가는 화면으로 보기: python -m kstock_bot log   (모의투자는 --test 추가)\n\n")

    def _roll(self, t: datetime) -> None:
        """날이 바뀌면 어제 파일을 로그/ 폴더로 옮기고 새 파일 시작."""
        today = log_day(t)
        if self._day == today:
            return
        old = self._day or self._file_day()
        self._day = today
        if old is None or old == today or not self.path.exists():
            return
        dest_dir = self.home / "로그"
        dest_dir.mkdir(exist_ok=True)
        dest, n = dest_dir / f"실시간로그_{old}.txt", 2
        while dest.exists():
            dest, n = dest_dir / f"실시간로그_{old}_{n}.txt", n + 1
        try:
            self.path.replace(dest)
        except OSError:
            pass                      # 다른 프로그램이 잡고 있으면 그냥 이어 씀 (기록이 사라지진 않음)

    def _file_day(self) -> Optional[date]:
        try:
            with self.path.open(encoding="utf-8-sig") as f:
                first = f.readline()
            m = re.search(r"(\d{4})-(\d{2})-(\d{2})", first)
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else None
        except (OSError, ValueError):
            return None


def follow(home: Path, lines: int = 60, poll: float = 1.0, stop: Callable[[], bool] = None, out=print) -> None:
    """실시간로그.txt 를 계속 따라가며 출력 (tail -f). 파일을 잡고 있지 않아서 봇의 날짜 넘김을 막지 않는다."""
    path = home / FILE
    pos, first = 0, True
    while not (stop and stop()):
        try:
            size = path.stat().st_size
        except FileNotFoundError:
            if first:
                out(f"(아직 로그가 없습니다: {path} — 봇을 켜면 생깁니다)")
                first = False
            time.sleep(poll)
            continue
        if size < pos:                # 날짜가 넘어가서 새 파일
            pos = 0
        if size > pos:
            with path.open("rb") as f:
                f.seek(pos)
                chunk = f.read()
            pos += len(chunk)
            text = chunk.decode("utf-8", errors="replace").lstrip("﻿")
            if first:
                text = "\n".join(text.splitlines()[-lines:])
                out(f"── {path} ──")
            out(text.rstrip("\n"))
            first = False
        time.sleep(poll)


# ------------------------------------------------------------------ AI 판단을 사람이 읽는 글로
WHO = {"claude": "Claude", "codex": "Codex", "council": "합의", "demo": "데모 판단자"}
ACT = {"BUY": "매수", "SELL": "매도", "ADJUST": "손절·익절가 조정", "SWING": "스윙 전환"}


def tool_summary(tools: List[str]) -> str:
    if not tools:
        return "도구 안 씀"
    return f"도구 {len(tools)}회 (" + ", ".join(f"{n}×{c}" if c > 1 else n for n, c in Counter(tools).items()) + ")"


def _f(x) -> Optional[float]:
    try:
        v = float(x)
        return v if v > 0 else None
    except (TypeError, ValueError):
        return None


def _px(market: str, v, base: Optional[float] = None) -> str:
    v = _f(v)
    if v is None:
        return "?"
    return fmt(market, v) + (f"({v / base - 1:+.1%})" if base else "")


def action_lines(market: str, a: dict, name: Callable[[str], str]) -> List[str]:
    act = str(a.get("action", "")).upper()
    sym = str(a.get("symbol", "")).strip()
    sym = sym.upper() if market == "US" else sym
    who = f"{name(sym)}({sym})" if name(sym) != sym else sym
    head = f"▶ {ACT.get(act, act)}  {who}"
    if act == "BUY":
        base = _f(a.get("limit"))
        head += (f"  지정가 {_px(market, a.get('limit'))} · 손절 {_px(market, a.get('stop'), base)} · "
                 f"익절 {_px(market, a.get('tp1'), base)} / {_px(market, a.get('tp2'), base)} · "
                 f"위험 {TIER_NAMES.get(norm_tier(a.get('risk')), a.get('risk'))}")
    elif act == "ADJUST":
        parts = []
        if _f(a.get("stop")):
            parts.append(f"손절 → {_px(market, a['stop'])}")
        if _f(a.get("tp2")):
            parts.append(f"2차 익절 → {_px(market, a['tp2'])}")
        if parts:
            head += "  " + " · ".join(parts)
    out = [head]
    if a.get("reason"):
        out.append(f"  사유: {a['reason']}")
    return out


def opinion_block(market: str, kind: str, r, name: Callable[[str], str]) -> str:
    """모델 하나의 판단 (시장 판단, 매매 제안과 사유, 안 산 종목과 이유, 다음에 볼 것)."""
    mk = {"KR": "국장", "US": "미장"}.get(market, market)
    label = WHO.get(r.who, r.who)
    model = "" if not r.model or r.model.lower() == r.who else f" · {r.model}"
    head = f"🧠 [{mk} {kind}] {label}{model} · {r.seconds:.0f}초 · {tool_summary(r.tools)}"
    if not r.ok:
        return f"{head}\n❌ 답 없음: {r.error or '?'}"
    d = r.data or {}
    out = [head]
    if d.get("plan"):                                           # 장전 브리핑
        out += ["오늘 계획:"] + [f"  {ln}" for ln in str(d["plan"]).strip().splitlines() if ln.strip()]
        watch = [w for w in d.get("watch") or [] if isinstance(w, dict)]
        if watch:
            out.append("관심 종목:")
            for w in watch[:10]:
                sym = str(w.get("symbol", ""))
                nm = w.get("name") or name(sym)
                line = f"  · {nm}({sym})" if nm and nm != sym else f"  · {sym}"
                line += f": {w.get('why', '')}" if w.get("why") else ""
                line += f" → 진입: {w['entry_idea']}" if w.get("entry_idea") else ""
                out.append(line)
        if d.get("avoid"):
            out.append("피할 것: " + " / ".join(str(x) for x in d["avoid"][:10]))
        return "\n".join(out)
    if "reviews" in d:                                          # Codex 심사
        out[0] = out[0].replace(f" {kind}]", " 매수안 심사]")
        if d.get("summary"):
            out.append(f"심사 의견: {d['summary']}")
        for rv in [x for x in d.get("reviews") or [] if isinstance(x, dict)]:
            sym = str(rv.get("symbol", ""))
            nm = name(sym)
            ok = str(rv.get("approve")).lower() in ("true", "1", "yes", "승인")
            fix = [f"{k} {_px(market, rv[k])}" for k in ("limit", "stop", "tp1", "tp2") if _f(rv.get(k))]
            out.append(f"{'✅ 승인' if ok else '❌ 거절'}  {nm + '(' + sym + ')' if nm != sym else sym}"
                       + (f"  수정: {' · '.join(fix)}" if fix and ok else ""))
            if rv.get("reason"):
                out.append(f"  사유: {rv['reason']}")
        return "\n".join(out)
    if d.get("summary"):
        out.append(f"시장 판단: {d['summary']}")
    acts = [a for a in d.get("actions") or [] if isinstance(a, dict)]
    for a in acts[:8]:
        out += action_lines(market, a, name)
    plans = [p for p in d.get("plans") or [] if isinstance(p, dict) and p.get("symbol")]
    for p in plans[:5]:
        sym = str(p["symbol"])
        nm = name(sym)
        base = _f(p.get("limit"))
        out.append(f"📋 조건부  {nm + '(' + sym + ')' if nm != sym else sym}  {_px(market, p.get('trigger'))} 돌파 시 "
                   f"{_px(market, p.get('limit'))} 매수 · 손절 {_px(market, p.get('stop'), base)} · "
                   f"익절 {_px(market, p.get('tp1'), base)} / {_px(market, p.get('tp2'), base)} · {p.get('valid_min') or 30}분")
        if p.get("reason"):
            out.append(f"  사유: {p['reason']}")
    if not acts and not plans:
        out.append("▶ 매매 제안 없음")
    passed = [p for p in d.get("pass") or [] if p]
    if passed:
        out.append("✋ 검토했지만 안 산 종목:")
        for p in passed[:6]:
            if isinstance(p, dict):
                sym = str(p.get("symbol", ""))
                nm = name(sym)
                out.append(f"  · {nm + '(' + sym + ')' if nm != sym else sym}: {p.get('reason', '')}")
            else:
                out.append(f"  · {p}")
    watch = [w for w in d.get("watch") or [] if w]
    if watch:
        out.append("👀 다음에 볼 것: " + " / ".join(str(w) for w in watch[:6]))
    return "\n".join(out)


def symbols_in(results) -> List[str]:
    seen = []
    for r in results:
        d = (r.data or {}) if r and r.ok else {}
        for key in ("actions", "plans", "pass", "watch"):
            for a in d.get(key) or []:
                if isinstance(a, dict) and a.get("symbol") and str(a["symbol"]) not in seen:
                    seen.append(str(a["symbol"]))
    return seen
