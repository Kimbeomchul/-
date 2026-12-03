"""Claude Code · Codex 용 MCP 서버 (stdio). 표준 라이브러리만 사용, 이 파일 하나로 단독 실행된다.

Claude Code(`claude -p --mcp-config ...`)·Codex(`codex exec -c mcp_servers.kstock...`)가 이 파일을 실행하고, 도구 호출을 봇의 로컬 API 로 전달한다.
  환경변수 KSTOCK_API   = http://127.0.0.1:<port>  (봇이 넣어줌)
           KSTOCK_TOKEN = 로컬 API 접근 토큰         (봇이 넣어줌)
직접 실행할 일은 없다.
"""
import json
import os
import sys
import urllib.request

API = os.environ.get("KSTOCK_API", "")
TOKEN = os.environ.get("KSTOCK_TOKEN", "")
AGENT = os.environ.get("KSTOCK_AGENT", "?")          # claude / codex (도구 호출 기록용)
VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")


def _http(method: str, path: str, body: dict = None, timeout: float = 90):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(API + path, data=data, method=method,
                                 headers={"X-Kstock-Token": TOKEN, "X-Kstock-Agent": AGENT,
                                          "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def _reply(msg_id, result=None, error=None) -> None:
    out = {"jsonrpc": "2.0", "id": msg_id}
    if error is not None:
        out["error"] = error
    else:
        out["result"] = result
    sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def handle(msg: dict) -> None:
    method, msg_id = msg.get("method"), msg.get("id")
    if msg_id is None:                      # 알림 (notifications/initialized 등) → 응답 없음
        return
    try:
        if method == "initialize":
            want = (msg.get("params") or {}).get("protocolVersion")
            _reply(msg_id, {"protocolVersion": want if want in VERSIONS else VERSIONS[1],
                            "capabilities": {"tools": {"listChanged": False}},
                            "serverInfo": {"name": "kstock", "version": "2.0"},
                            "instructions": "한국·미국 주식 시세/수급/계좌 조회 도구. 모두 읽기 전용."})
        elif method == "ping":
            _reply(msg_id, {})
        elif method == "tools/list":
            _reply(msg_id, {"tools": _http("GET", "/tools")["tools"]})
        elif method == "tools/call":
            p = msg.get("params") or {}
            try:
                r = _http("POST", "/call", {"name": p.get("name"), "arguments": p.get("arguments") or {}})
            except Exception as e:
                r = {"ok": False, "error": f"봇 로컬 API 연결 실패: {e}"}
            if r.get("ok"):
                text = json.dumps(r["result"], ensure_ascii=False, separators=(",", ":"), default=str)
                _reply(msg_id, {"content": [{"type": "text", "text": text}], "isError": False})
            else:
                _reply(msg_id, {"content": [{"type": "text", "text": "오류: " + str(r.get("error"))}], "isError": True})
        elif method in ("resources/list", "prompts/list"):
            _reply(msg_id, {method.split("/")[0]: []})
        else:
            _reply(msg_id, error={"code": -32601, "message": f"Method not found: {method}"})
    except Exception as e:
        _reply(msg_id, error={"code": -32603, "message": str(e)[:300]})


def main() -> None:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            _reply(None, error={"code": -32700, "message": "Parse error"})
            continue
        for m in (msg if isinstance(msg, list) else [msg]):
            handle(m)


if __name__ == "__main__":
    try:
        sys.stdin.reconfigure(encoding="utf-8")
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    main()
