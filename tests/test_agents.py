"""Claude / Codex 호출부 + 두 모델 합의.

진짜 claude·codex 대신 '가짜 실행 파일'을 만들어 쓴다. 가짜도 봇이 넘겨준 MCP 설정으로 mcp_server.py 를 띄우고
get_account 도구를 실제로 호출한 뒤 답한다 → 봇 ↔ MCP ↔ 로컬 API 연결까지 검증된다.
"""
import json
import os
import stat
import sys
from datetime import datetime, time
from pathlib import Path

import pytest

from kstock_bot.agent import Council
from kstock_bot.api import ToolServer
from kstock_bot.config import Config
from kstock_bot.demo import VirtualClock, make_demo_bot
from kstock_bot.tools import Tools

MCP_CLIENT = r'''
import json, os, subprocess, sys
def call_get_account(command, args, env):
    p = subprocess.Popen([command, *args], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                         encoding="utf-8", env=dict(os.environ, **env))
    def send(m):
        p.stdin.write(json.dumps(m) + "\n"); p.stdin.flush()
    def rpc(i, method, params):
        send({"jsonrpc": "2.0", "id": i, "method": method, "params": params})
        return json.loads(p.stdout.readline())
    init = rpc(1, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "fake"}})
    send({"jsonrpc": "2.0", "method": "notifications/initialized"})
    tools = rpc(2, "tools/list", {})["result"]["tools"]
    acc = rpc(3, "tools/call", {"name": "get_account", "arguments": {}})["result"]
    p.stdin.close(); p.wait(10)
    return {"proto": init["result"]["protocolVersion"], "tools": len(tools), "account_ok": not acc["isError"],
            "kr_cash": json.loads(acc["content"][0]["text"]).get("KR", {}).get("cash")}
'''

FAKE_CLAUDE = MCP_CLIENT + r'''
args = sys.argv[1:]
prompt = sys.stdin.read()
mode = os.environ.get("FAKE_CLAUDE_MODE", "ok")
if mode == "limit":
    print(json.dumps({"type": "result", "is_error": True, "result": "Claude usage limit reached · resets 3pm"}))
    sys.exit(1)
if mode == "oldcli" and "--effort" in args:
    print("error: unknown option '--effort'", file=sys.stderr); sys.exit(1)
assert "--strict-mcp-config" in args and "mcp__kstock" in args
cfg = json.load(open(args[args.index("--mcp-config") + 1], encoding="utf-8"))["mcpServers"]["kstock"]
seen = call_get_account(cfg["command"], cfg["args"], cfg["env"])
ans = json.loads(os.environ.get("FAKE_CLAUDE_ANSWER", '{"summary": "c", "actions": []}'))
ans["seen"] = seen
print(json.dumps({"type": "result", "is_error": False, "result": "판단:\n```json\n" + json.dumps(ans) + "\n```"}))
'''

FAKE_CODEX = MCP_CLIENT + r'''
import tomllib
args = sys.argv[1:]
prompt = sys.stdin.read()
assert args[:2] == ["-a", "never"] and "exec" in args and args[-1] == "-"
mode = os.environ.get("FAKE_CODEX_MODE", "ok")
print(json.dumps({"type": "thread.started", "thread_id": "t"}))
if mode == "limit":
    print(json.dumps({"type": "turn.failed", "error": {"message": "You've hit your usage limit. Try again in 2 hours."}}))
    sys.exit(1)
conf = {}
for i, a in enumerate(args):
    if a == "-c":
        k, v = args[i + 1].split("=", 1)
        conf[k] = tomllib.loads("v = " + v)["v"]
assert conf["mcp_servers.kstock.default_tools_approval_mode"] == "approve"
seen = call_get_account(conf["mcp_servers.kstock.command"], conf["mcp_servers.kstock.args"],
                        conf["mcp_servers.kstock.env"])
ans = json.loads(os.environ.get("FAKE_CODEX_ANSWER", '{"summary": "x", "actions": []}'))
ans["seen"] = seen
out = args[args.index("-o") + 1]
open(out, "w", encoding="utf-8").write(json.dumps(ans))
print(json.dumps({"type": "item.completed", "item": {"id": "i1", "type": "agent_message", "text": json.dumps(ans)}}))
print(json.dumps({"type": "turn.completed", "usage": {}}))
'''


def _exe(path: Path, body: str) -> str:
    path.write_text(f"#!{sys.executable}\n" + body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return str(path)


@pytest.fixture
def setup(tmp_path):
    day = datetime(2026, 12, 3).date()
    clock = VirtualClock(datetime.combine(day, time(10, 0)))
    with clock:
        bot = make_demo_bot(tmp_path / "home", clock, day)
        server = ToolServer(Tools(bot)).start()
        c = _exe(tmp_path / "claude", FAKE_CLAUDE)
        x = _exe(tmp_path / "codex", FAKE_CODEX)
        council = Council(bot.home, Config().claude, Config().codex, server, claude_exe=c, codex_exe=x)
        yield bot, council, server, tmp_path
        server.stop()


BUY = {"action": "BUY", "symbol": "900001", "limit": 23100, "stop": 22700, "tp1": 23450, "tp2": 23800,
       "risk": "normal", "reason": "수급"}


def test_claude_finds_codex_approves_then_buy(setup, monkeypatch):
    bot, council, server, _ = setup
    monkeypatch.setenv("FAKE_CLAUDE_ANSWER", json.dumps({"summary": "외국인 매수세", "actions": [BUY],
                                                         "pass": [{"symbol": "900003", "reason": "거래량 부족"}]}))
    monkeypatch.setenv("FAKE_CODEX_ANSWER", json.dumps({"summary": "근거 확인", "reviews": [
        {"symbol": "900001", "action": "BUY", "approve": True, "reason": "수급 확인", "stop": 22800, "risk": "high"}]}))
    r = council.cycle("KR", "장중 판단", {"a": 1}, "규칙")
    assert r.ok and r.who == "council"
    assert r.data["actions"] == [{"action": "BUY", "symbol": "900001", "risk": "high",
                                  "reason": "Claude: 수급 / Codex 승인: 수급 확인",
                                  "limit": 23100, "stop": 22800, "tp1": 23450, "tp2": 23800}]
    assert r.tools == ["get_account", "get_account"]          # 두 모델 각각 MCP 도구를 실제로 호출
    assert [p.who for p in r.parts] == ["claude", "codex"]
    bot.log_opinions("KR", "판단", r)                         # 실시간로그.txt 에 판단·심사 사유
    log = (bot.home / "실시간로그.txt").read_text(encoding="utf-8-sig")
    claude = log[log.index("🧠 [국장 판단] Claude"):log.index("🧠 [국장 매수안 심사] Codex")]
    assert "sonnet" in claude and "도구 1회 (get_account)" in claude and "시장 판단: 외국인 매수세" in claude
    assert "▶ 매수  데모로봇(900001)  지정가 23,100원 · 손절 22,700원(-1.7%)" in claude and "사유: 수급" in claude
    assert "✋ 검토했지만 안 산 종목:" in claude and "데모반도체(900003): 거래량 부족" in claude
    codex = log[log.index("🧠 [국장 매수안 심사] Codex"):]
    assert "✅ 승인  데모로봇(900001)  수정: stop 22,800원" in codex and "사유: 수급 확인" in codex
    assert "🤝 [국장 Codex 심사 결과]" in log and "BUY 900001: Codex 승인 ✅" in log
    raw = list((bot.home / "claude_기록").glob("*.jsonl"))[0].read_text(encoding="utf-8")
    assert '"who": "claude"' in raw and '"who": "codex"' in raw and '"kind": "심사"' in raw


def test_codex_rejects_means_no_buy_but_sells_go_through(setup, monkeypatch):
    bot, council, *_ = setup
    monkeypatch.setenv("FAKE_CLAUDE_ANSWER", json.dumps({"summary": "c", "actions": [
        BUY, {"action": "SELL", "symbol": "900002", "reason": "추세 꺾임"}]}))
    monkeypatch.setenv("FAKE_CODEX_ANSWER", json.dumps({"summary": "x", "reviews": [
        {"symbol": "900001", "action": "BUY", "approve": False, "reason": "대형주라 하루 1%도 안 움직임"}]}))
    r = council.cycle("KR", "장중 판단", {}, "규칙")
    assert r.ok and r.data["actions"] == [{"action": "SELL", "symbol": "900002", "reason": "추세 꺾임"}]
    assert "Codex 거절 → 보류 (대형주라" in r.notes[0]
    res = bot.apply_cycle("KR", r)
    assert res == ["매도 데모전자(900002): 보유 안 함"]                 # 매도는 Claude 판단대로 바로 (심사 없음)
    log = (bot.home / "실시간로그.txt").read_text(encoding="utf-8-sig")
    assert "❌ 거절  데모로봇(900001)" in log and "Codex 거절 → 보류" in log


def test_no_buy_means_codex_not_called(setup, monkeypatch):
    bot, council, server, _ = setup
    monkeypatch.setenv("FAKE_CLAUDE_ANSWER", json.dumps({"summary": "c", "actions": []}))
    monkeypatch.setenv("FAKE_CODEX_MODE", "limit")             # 불리면 한도 걸림 → 안 불려야 함
    r = council.cycle("KR", "장중 판단", {}, "규칙")
    assert r.ok and r.parts == [r] and not council.codex.cooling()


def test_codex_limit_pauses_codex_and_blocks_new_trades(setup, monkeypatch):
    bot, council, *_ = setup
    monkeypatch.setenv("FAKE_CLAUDE_ANSWER", json.dumps({"summary": "c", "actions": [
        BUY, {"action": "ADJUST", "symbol": "900002", "stop": 60000}]}))
    monkeypatch.setenv("FAKE_CODEX_MODE", "limit")
    r = council.cycle("KR", "장중 판단", {}, "규칙")
    assert council.codex.cooling() and council.codex.cooldown_until.hour == 12
    assert r.data["actions"] == [{"action": "ADJUST", "symbol": "900002", "stop": 60000}]
    assert "Codex 심사 응답 없음" in r.notes[0]
    r2 = council.cycle("KR", "장중 판단", {}, "규칙")          # 쉬는 동안은 Codex 를 부르지 않음
    assert "사용 한도로" in r2.notes[0] and "보류" in r2.notes[0]


def test_claude_limit_sets_cooldown(setup, monkeypatch):
    bot, council, *_ = setup
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "limit")
    r = council.cycle("KR", "장중 판단", {}, "규칙")
    assert not r.ok and r.limit_hit and council.cooling() and council.cooldown_until.hour == 15
    bot.agent = council
    bot.apply_cycle("KR", r)
    assert bot.state.claude_cooldown_until.startswith("2026-12-03T15:00")
    log = (bot.home / "실시간로그.txt").read_text(encoding="utf-8-sig")
    assert "❌ 답 없음: Claude usage limit reached" in log and "판단 쉼" in log


def test_old_claude_cli_falls_back_to_basic_flags(setup, monkeypatch):
    bot, council, *_ = setup
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "oldcli")
    r = council.claude.run("hi", "sonnet", "medium", 60, web=False)
    assert r.ok and council.claude.minimal_flags
    assert r.data["seen"]["account_ok"] and r.data["seen"]["tools"] == 11


def test_claude_alone_when_codex_missing(tmp_path, monkeypatch):
    day = datetime(2026, 12, 3).date()
    clock = VirtualClock(datetime.combine(day, time(10, 0)))
    with clock:
        bot = make_demo_bot(tmp_path / "home", clock, day)
        server = ToolServer(Tools(bot)).start()
        monkeypatch.setattr("kstock_bot.agent.shutil.which", lambda name: None)
        council = Council(bot.home, Config().claude, Config().codex, server, claude_exe=_exe(tmp_path / "claude", FAKE_CLAUDE))
        monkeypatch.setenv("FAKE_CLAUDE_ANSWER", json.dumps({"summary": "c", "actions": [BUY]}))
        r = council.cycle("KR", "장중 판단", {}, "규칙")
        server.stop()
    assert not council.codex.available and "Codex 미설치" in council.status
    assert r.ok and r.data["actions"][0]["symbol"] == "900001"
    assert r.data["seen"]["kr_cash"] == 2_000_000


def test_codex_command_line(setup):
    bot, council, server, _ = setup
    cmd = council.codex.command(Path("out.txt"))
    assert cmd[1:4] == ["-a", "never", "--search"] and "exec" in cmd and "--ephemeral" in cmd
    assert cmd[cmd.index("-s") + 1] == "read-only" and cmd[-1] == "-"
    env = [c for c in cmd if c.startswith("mcp_servers.kstock.env=")][0]
    assert server.token in env and 'KSTOCK_AGENT="codex"' in env


def test_codex_is_pointed_at_what_claude_did_not_check(setup):
    bot, council, server, _ = setup
    seen, unseen = Council.blind_spots("KR", [BUY], [("candles", {"symbol": "900001", "interval": "5m"}),
                                                     ("investor_flows", {"symbol": "900001"}),
                                                     ("market_overview", {"market": "KR"})])
    assert "900001: candles(5m), investor_flows" in seen and "전체: market_overview" in seen
    assert "1분봉" in unseen and "일봉" in unseen and "호가" in unseen and "뉴스" in unseen
    assert "5분봉" not in unseen and "외인·기관 수급" not in unseen
    p = council.review_prompt("KR", "장중", {}, "규칙", "s", [BUY], 150,
                              [("candles", {"symbol": "900001", "interval": "5m"})])
    assert "두 번째 눈" in p and "Claude 가 안 본 것" in p and "900001: candles(5m)" in p


@pytest.mark.parametrize("approved", [True, False])
def test_codex_proposes_and_claude_reviews_scalp_entries(setup, monkeypatch, approved):
    _, council, *_ = setup
    council.codex.cfg.primary = True
    monkeypatch.setenv("FAKE_CODEX_ANSWER", json.dumps({"actions": [BUY], "plans": [
        dict(BUY, symbol="900003", trigger=23000)]}))
    monkeypatch.setenv("FAKE_CLAUDE_ANSWER", json.dumps({"reviews": [
        {"symbol": BUY["symbol"], "action": "BUY", "approve": approved}]}))
    result = council.cycle("KR", "장중", {}, "규칙")
    assert [part.who for part in result.parts] == ["codex", "claude"]
    assert bool(result.data["actions"]) == approved
    assert result.data["plans"] == []
    assert "Claude" in result.notes[0]


def test_primary_scalp_invokes_astra_medium_fast(setup, monkeypatch):
    from kstock_bot.config import apply_scalp

    _, council, *_ = setup
    council.codex.cfg = apply_scalp(Config()).codex
    run = council.codex.run
    calls = []

    def capture(prompt, timeout, effort=None):
        assert f"{timeout}초 안에" in prompt and timeout == 45
        calls.append(council.codex.command(Path("out.txt"), effort))
        return run(prompt, timeout, effort)

    monkeypatch.setattr(council.codex, "run", capture)
    monkeypatch.setenv("FAKE_CODEX_ANSWER", json.dumps({"actions": []}))
    assert council.cycle("US", "분봉 확인", {}, "규칙", quick=True).ok
    assert calls[0][calls[0].index("-m") + 1] == "gpt-6.2-astra"
    assert 'model_reasoning_effort="medium"' in calls[0]
    assert 'service_tier="priority"' in calls[0]
