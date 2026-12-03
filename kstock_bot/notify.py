"""알림: 콘솔 + 로그 파일은 항상, 텔레그램은 설정했을 때만."""
import json
import os
import urllib.request
from pathlib import Path

from .net import now_kst


class Notifier:
    def __init__(self, log_dir: Path):
        self.dir = log_dir
        self.tg_token = os.environ.get("TELEGRAM_BOT_TOKEN")
        self.tg_chat = os.environ.get("TELEGRAM_CHAT_ID")

    def send(self, text: str, push: bool = True) -> None:
        """push=False 면 콘솔·로그에만 (텔레그램은 매매가 있을 때만 울리게)."""
        stamp = f"[{now_kst():%m-%d %H:%M}]"
        print(f"\n{stamp}\n{text}", flush=True)
        log = self.dir / f"알림_{now_kst():%Y%m}.log"
        with log.open("a", encoding="utf-8") as f:
            f.write(f"{stamp}\n{text}\n\n")
        if push and self.tg_token and self.tg_chat:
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
