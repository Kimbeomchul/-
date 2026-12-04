"""알림: 콘솔 + 실시간로그.txt 는 항상, 텔레그램은 설정했을 때만."""
import json
import os
import sqlite3
import threading
import urllib.request
from pathlib import Path

from .livelog import LiveLog


class Notifier:
    def __init__(self, log_dir: Path, title: str = ""):
        self.live = LiveLog(log_dir, title)
        self.path = self.live.path
        self.tg_token = os.environ.get("TELEGRAM_BOT_TOKEN")
        self.tg_chat = os.environ.get("TELEGRAM_CHAT_ID")
        if self.tg_token and self.tg_chat:
            self.outbox = log_dir / "telegram.sqlite3"
            self.wake = threading.Event()
            with sqlite3.connect(self.outbox) as db:
                db.execute("CREATE TABLE IF NOT EXISTS messages (id INTEGER PRIMARY KEY, body TEXT NOT NULL)")
            threading.Thread(target=self._deliver, daemon=True, name="telegram").start()

    def send(self, text: str, push: bool = True, telegram: str = None) -> None:
        """text 는 화면·실시간로그.txt 에. push=False 면 텔레그램은 안 보냄 (매매가 있을 때만 울리게).
        telegram 을 주면 텔레그램에는 그 짧은 글을 보낸다."""
        self.live.write(text)
        if push and self.tg_token and self.tg_chat:
            try:
                with sqlite3.connect(self.outbox) as db:
                    db.execute("INSERT INTO messages(body) VALUES (?)", ((telegram or text)[:4000],))
                self.wake.set()
            except sqlite3.Error as err:
                print(f"(텔레그램 전송 대기열 저장 실패: {type(err).__name__})", flush=True)

    def _deliver(self):
        while True:
            self.wake.clear()
            try:
                with sqlite3.connect(self.outbox) as db:
                    row = db.execute("SELECT id, body FROM messages ORDER BY id LIMIT 1").fetchone()
                if row:
                    self._telegram(row[1])
                    with sqlite3.connect(self.outbox) as db:
                        db.execute("DELETE FROM messages WHERE id = ?", (row[0],))
                    continue
            except Exception as err:
                # HTTP 예외 원문에는 봇 토큰을 포함한 URL이 들어갈 수 있다.
                print(f"(텔레그램 전송 대기: {type(err).__name__})", flush=True)
                threading.Event().wait(15)
                continue
            self.wake.wait(30)

    def _telegram(self, text: str) -> None:
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{self.tg_token}/sendMessage",
            data=json.dumps({"chat_id": self.tg_chat, "text": text[:4000]}).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=10) as response:
            if not json.load(response).get("ok"):
                raise ValueError("Telegram 응답 미확인")
