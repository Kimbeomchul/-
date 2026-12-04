"""봇 프로세스 안에서 도는 로컬 데이터 API (127.0.0.1 전용).

Claude Code 가 띄우는 MCP 서버(mcp_server.py)는 이 API 를 호출만 한다.
→ 토스 토큰은 봇 프로세스 하나만 갖고 있어서 '토큰 1개만 유효' 규칙과 충돌하지 않는다.
무작위 토큰을 모르면 호출할 수 없다.
"""
import json
import secrets
import threading
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class ToolServer:
    def __init__(self, tools, log=print):
        self.tools = tools
        self.token = secrets.token_hex(16)
        self.log = log
        self.calls = {}                       # 판단 모델별로 이번 주기에 부른 도구 {"claude": [...], "codex": [...]}
        self.call_args = {}                   # 같은 순서로 인자까지 {"claude": [(이름, 인자), ...]} — Codex 심사용
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):        # 콘솔 조용히
                pass

            def _send(self, code: int, obj) -> None:
                body = json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _auth(self) -> bool:
                if self.headers.get("X-Kstock-Token") != outer.token:
                    self._send(403, {"ok": False, "error": "forbidden"})
                    return False
                return True

            def do_GET(self):
                if not self._auth():
                    return
                if self.path == "/tools":
                    self._send(200, {"ok": True, "tools": outer.tools.specs()})
                else:
                    self._send(404, {"ok": False, "error": "not found"})

            def do_POST(self):
                if not self._auth():
                    return
                if self.path != "/call":
                    return self._send(404, {"ok": False, "error": "not found"})
                try:
                    n = int(self.headers.get("Content-Length") or 0)
                    req = json.loads(self.rfile.read(n) or b"{}")
                    name, args = req.get("name"), req.get("arguments") or {}
                    who = self.headers.get("X-Kstock-Agent") or "?"
                    outer.calls.setdefault(who, []).append(name)
                    outer.call_args.setdefault(who, []).append((name, args))
                    result = outer.tools.call(name, args)
                    self._send(200, {"ok": True, "result": result})
                except TypeError as e:
                    self._send(200, {"ok": False, "error": f"잘못된 인자: {e}"})
                except Exception as e:
                    outer.log(f"(도구 오류 {e.__class__.__name__}: {e})")
                    self._send(200, {"ok": False, "error": f"{e.__class__.__name__}: {e}"[:500],
                                     "trace": traceback.format_exc(limit=2)[-300:]})

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.httpd.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def start(self) -> "ToolServer":
        self._thread.start()
        return self

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
