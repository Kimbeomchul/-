"""알림: 콘솔 + 로그 파일은 항상, 텔레그램은 설정했을 때만."""
import json
import os
import urllib.request
from pathlib import Path

from .models import Decision, Signal
from .net import now_kst


def format_signal(s: Signal, base: float = None) -> str:
    """base: 수익률 기준가 (체결 후에는 체결가). 없으면 추격 금지 가격 기준."""
    b = base or s.entry_high
    pct = lambda p: f"{p / b - 1:+.1%}"
    return (
        f"🟢 [진입 신호] {s.name}({s.code}) · {s.setup}\n"
        f"현재가 {s.price:,.0f}원\n"
        f"진입가 {s.entry_low:,.0f} ~ {s.entry_high:,.0f}원  (⚠️ {s.entry_high:,.0f}원 넘으면 추격 금지)\n"
        f"수량   {s.qty}주  (약 {s.entry_high * s.qty:,.0f}원)\n"
        f"손절가 {s.stop:,.0f}원 ({pct(s.stop)})  → 최대 손실 약 {s.risk_won:,}원\n"
        f"익절1  {s.tp1:,.0f}원 ({pct(s.tp1)})  → 절반 매도 (이후 손절가는 본전)\n"
        f"익절2  {s.tp2:,.0f}원 ({pct(s.tp2)})  → 나머지 매도\n"
        f"근거: {s.reason}\n"
        f"원칙: 14:30 이후 신규 진입 금지 · 15:00에 정리/스윙 판단"
    )


def format_decision(name: str, d: Decision) -> str:
    icon = {"SELL_ALL": "🔴", "SELL_HALF": "🟡", "SWING": "🔵", "HOLD": "⚪"}[d.action]
    label = {"SELL_ALL": "전량 매도", "SELL_HALF": "절반 매도", "SWING": "스윙 전환", "HOLD": "보유"}[d.action]
    return f"{icon} [{label}] {name}({d.code}) 현재가 {d.price:,.0f}원\n{d.reason}"


class Notifier:
    def __init__(self, log_dir: Path):
        self.log = log_dir / f"알림_{now_kst():%Y%m}.log"
        self.tg_token = os.environ.get("TELEGRAM_BOT_TOKEN")
        self.tg_chat = os.environ.get("TELEGRAM_CHAT_ID")

    def send(self, text: str) -> None:
        stamp = f"[{now_kst():%m-%d %H:%M}]"
        print(f"\n{stamp}\n{text}", flush=True)
        with self.log.open("a", encoding="utf-8") as f:
            f.write(f"{stamp}\n{text}\n\n")
        if self.tg_token and self.tg_chat:
            self._telegram(text)

    def _telegram(self, text: str) -> None:
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{self.tg_token}/sendMessage",
            data=json.dumps({"chat_id": self.tg_chat, "text": text}).encode(),
            headers={"Content-Type": "application/json"},
        )
        try:
            urllib.request.urlopen(req, timeout=10).read()
        except Exception as e:  # 알림 실패가 매매 판단을 멈추면 안 됨
            print(f"(텔레그램 전송 실패: {e})", flush=True)
