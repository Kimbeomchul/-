"""매매일지 + 분석용 묶음 내보내기.

  매매일지.jsonl  매수·매도마다 한 줄 (진입 방식, 시간대, 위험 등급, 장 분위기, 근거, 결과)
  python -m kstock_bot export [--test] [--days 14]
      → 분석용_YYYYMMDD_HHMM.zip : 매매일지 · 거래내역 · 실시간 로그 · AI 답 원문 · 설정 · 요약 통계
      이 zip 을 Claude 에게 주면 무엇이 잘 됐고 안 됐는지 분석해서 설정·프롬프트를 고칠 수 있다.
"""
import json
import zipfile
from collections import defaultdict, deque
from dataclasses import asdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, List

from .net import now_kst

FILE = "매매일지.jsonl"


class Journal:
    def __init__(self, home: Path):
        self.path = home / FILE
        self.recent = defaultdict(lambda: deque(maxlen=12))
        self.open_trades = {}
        if self.path.exists():
            with self.path.open(encoding="utf-8") as f:
                for line in f:
                    try:
                        self._remember(json.loads(line))
                    except ValueError:
                        continue

    def _remember(self, record):
        if not isinstance(record, dict) or not record.get("market") or not record.get("symbol"):
            return
        key = (record["market"], record["symbol"])
        if record.get("type") == "entry" and isinstance(record.get("qty"), int):
            self.open_trades[key] = {"qty": record["qty"], "sold": 0, "pnl": 0.0}
        elif record.get("type") == "exit":
            if record.get("closed"):
                self.open_trades.pop(key, None)
                if record.get("review"):
                    self.recent[key[0]].append(record["review"])
            elif key in self.open_trades:
                trade = self.open_trades[key]
                trade["sold"] += record.get("qty") or 0
                trade["pnl"] += record.get("pnl") or 0.0

    def write(self, rec: dict) -> None:
        rec = dict(rec, time=now_kst().isoformat(timespec="seconds"))
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
        self._remember(rec)


def load(path: Path) -> List[dict]:
    out = []
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                out.append(json.loads(line))
            except ValueError:
                pass
    return out


def round_trips(events: List[dict]) -> List[dict]:
    """매수 1번 + 그 뒤 매도들 → 거래 1건 (손익 합계, 보유 시간, 마지막 매도 방식)."""
    open_: Dict[str, dict] = {}
    done = []
    for e in events:
        key = f"{e.get('market')}:{e.get('symbol')}"
        if e.get("type") == "entry":
            open_[key] = dict(e, exits=[], pnl=0.0, sold=0)
        elif e.get("type") == "exit" and key in open_:
            t = open_[key]
            t["exits"].append(e)
            t["pnl"] += e.get("pnl") or 0.0
            t["sold"] += e.get("qty") or 0
            if e.get("closed"):
                t["exit_time"], t["last_kind"] = e["time"], e.get("kind")
                cost = (t.get("price") or 0) * (t.get("qty") or 0)
                t["pnl_pct"] = t["pnl"] / cost if cost else 0.0
                t["hold_min"] = round((datetime.fromisoformat(e["time"]) -
                                       datetime.fromisoformat(t["time"])).total_seconds() / 60)
                done.append(open_.pop(key))
    return done


def _stats(trips: List[dict], key) -> List[str]:
    g = defaultdict(list)
    for t in trips:
        g[key(t)].append(t)
    rows = []
    for k, ts in sorted(g.items(), key=lambda kv: -len(kv[1])):
        wins = sum(1 for t in ts if t["pnl"] > 0)
        avg = sum(t.get("pnl_pct", 0) for t in ts) / len(ts)
        rows.append(f"  {str(k):<14} {len(ts):>3}건  승률 {wins / len(ts):>4.0%}  평균 {avg:+.2%}")
    return rows


def summary(trips: List[dict]) -> str:
    if not trips:
        return "아직 끝난 거래가 없습니다."
    out = [f"끝난 거래 {len(trips)}건 · 승률 {sum(1 for t in trips if t['pnl'] > 0) / len(trips):.0%}"]
    for title, key in (("시장", lambda t: t.get("market")),
                       ("진입 방식", lambda t: t.get("source") or "?"),
                       ("세션", lambda t: t.get("session") or "정규장"),
                       ("위험 등급", lambda t: t.get("tier")),
                       ("장 분위기", lambda t: t.get("regime") or "?"),
                       ("진입 시각", lambda t: (t.get("time") or "")[11:13] + "시"),
                       ("끝난 방식", lambda t: t.get("last_kind")),
                       ("보유 시간", lambda t: "30분 이내" if (t.get("hold_min") or 0) <= 30 else
                        "2시간 이내" if t["hold_min"] <= 120 else "2시간 넘게")):
        out += ["", f"[{title}별]"] + _stats(trips, key)
    return "\n".join(out)


def export(home: Path, days: int = 14, cfg=None) -> Path:
    since = (now_kst() - timedelta(days=days)).strftime("%Y%m%d")
    out = home / f"분석용_{now_kst():%Y%m%d_%H%M}.zip"
    events = load(home / FILE)
    trips = round_trips(events)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("요약.txt", summary(trips))
        z.writestr("거래별.json", json.dumps(trips, ensure_ascii=False, indent=1, default=str))
        for name in (FILE, "거래내역.csv", "거래내역.txt", "잔고.txt", "state.json", "실시간로그.txt"):
            if (home / name).exists():
                z.write(home / name, name)
        for p in sorted((home / "로그").glob("실시간로그_*.txt")):
            if p.stem.split("_")[1].replace("-", "")[:8] >= since:
                z.write(p, f"로그/{p.name}")
        for p in sorted((home / "claude_기록").glob("*.jsonl")):
            if p.stem >= since:
                z.write(p, f"claude_기록/{p.name}")
        if cfg is not None:
            z.writestr("설정.json", json.dumps(asdict(cfg), ensure_ascii=False, indent=1, default=str))
        z.writestr("읽어주세요.txt",
                   "주식 봇 분석용 묶음\n"
                   "- 요약.txt: 진입 방식·세션·위험 등급·장 분위기·시간대·끝난 방식별 승률\n"
                   "- 거래별.json / 매매일지.jsonl: 거래마다 진입 근거·숫자·결과\n"
                   "- 실시간로그.txt, 로그/: Claude·Codex 판단 사유와 봇 동작 전체\n"
                   "- claude_기록/: AI 답 원문\n- 설정.json: 그때의 설정값\n"
                   "Claude 에게 이 zip 을 주고 '분석해서 고도화해줘' 라고 하면 됩니다.\n")
    return out
