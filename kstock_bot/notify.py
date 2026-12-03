"""알림: 콘솔 + 실시간로그.txt 는 항상, 텔레그램은 설정했을 때만."""
import json
import os
import urllib.request
from pathlib import Path

from .livelog import LiveLog


class Notifier:
    def __init__(self, log_dir: Path, title: str = ""):
        self.live = LiveLog(log_dir, title)
        self.path = self.live.path
        self.tg_token = os.environ.get("TELEGRAM_BOT_TOKEN")
        self.tg_chat = os.environ.get("TELEGRAM_CHAT_ID")

    def send(self, text: str, push: bool = True, telegram: str = None) -> None:
        """text 는 화면·실시간로그.txt 에. push=False 면 텔레그램은 안 보냄 (매매가 있을 때만 울리게).
        telegram 을 주면 텔레그램에는 그 짧은 글을 보낸다."""
        self.live.write(text)
        if push and self.tg_token and self.tg_chat:
            self._telegram(telegram or text)

    def _telegram(self, text: str) -> None:
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{self.tg_token}/sendMessage",
            data=json.dumps({"chat_id": self.tg_chat, "text": text[:4000]}).encode(),
            headers={"Content-Type": "application/json"},
        )
        try:
            urllib.request.urlopen(req, timeout=10).read()
        except Exception as e:  # 알림 실패가 매매 판단을 멈추면 안 됨
            print(f"(텔레그램 전송 실패: {e})", flush=True)
