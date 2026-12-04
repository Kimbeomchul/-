"""판단 모델 — API 키 없이 구독형 CLI 를 사용한다.

  Claude : Claude Pro 구독의 Claude Code (`claude -p`)          ← 주 판단
  Codex  : ChatGPT 구독의 OpenAI Codex CLI (`codex exec`)      ← 설치돼 있으면 두 번째 의견

모델 선택 (Claude)
  - 매 주기 판단 (하루 수십 번): Sonnet. Pro 사용 한도를 Opus 보다 훨씬 덜 쓰고 빨라서 장중 판단에 맞음.
    매수 수량·손절폭·손실 한도는 봇이 강제하므로, 주기 판단에 Opus 급 깊이까지는 필요 없다.
  - 장 시작 전 브리핑 (시장당 하루 1번): Opus. 오늘 계획·관심 종목을 깊게 짜는 데만 사용. 실패하면 Sonnet.
  config.py 의 ClaudeConfig / CodexConfig 에서 바꿀 수 있다.

두 모델 모두 같은 질문을 동시에 받고, kstock MCP 도구로 시세·분봉·수급·계좌를 직접 조회한 뒤 JSON 주문안을 낸다.
Codex 가 있으면 둘이 같은 매매를 말할 때만 실행한다 (consensus.py). 봇은 그 주문안을 위험 규칙으로 다시 검사한다.
응답이 없거나 실패하면 그 주기는 신규 매수 없이 넘어간다
(보유 종목의 손절·익절은 토스 서버 조건주문 / 봇이 모델과 상관없이 처리).
"""
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import List, Optional

from .config import ClaudeConfig, CodexConfig, ExtConfig
from .consensus import apply_review, merge, risk_reducing_only, split_for_review
from .net import KST, now_kst

MARKET_NAME = {"KR": "국장(한국)", "US": "미장(미국)"}
MCP_SERVER = str(Path(__file__).resolve().with_name("mcp_server.py"))

PRINCIPLES = """## 내 매매 원칙 (꼭 지켜)
1. 하루 전체 시드의 +2%는 먹는다는 마인드 — 기회가 보이면 적극적으로 들어간다. 다만 근거 없는 억지 매매는 안 한다.
   오늘 오른 종목도 좋다: 거래량 실린 첫 눌림, VWAP 재돌파, 고점 돌파 재시도면 진입 자리다. 꼭대기에서 장대양봉을 쫓지만 않으면 된다.
   위험은 봇이 수량·손절로 관리하니, 재료·수급·차트 중 2가지 이상이 맞으면 들어가라.
   오늘 목표(전체 +2%)를 이미 달성했으면 더 까다롭게 고르고, 번 돈을 지키는 쪽을 우선한다.
2. 손실은 최소화 — 손절가는 차트 근거(직전 저점, VWAP·돌파 가격 바로 아래) 바로 밑에 둔다. 애매하면 들어가지 않는다.
3. 너무 위험한 종목(급등 중인 테마주, 소형주, 호가 얇은 종목, 뉴스 불확실)은 risk 를 "high"/"very_high" 로 → 봇이 소액만 산다.
4. 나는 단타로 시드를 불린다. 거래량이 지금 터지는(평소의 몇 배) 중소형 모멘텀주를 조금 사서 짧게 치고 나온다.
   후보는 '지금 터지는 순서'(score)로 정렬돼 있다 — 위쪽부터 본다. 오늘 안에 1차 익절가까지 갈 힘(거래량·변동성·재료·수급 쏠림)이 핵심.
   변동성 큰 종목은 손절을 차트 근거로 넉넉히(직전 눌림 저점 아래) 잡아라 — 봇이 수량을 줄여서 잃는 돈은 같게 맞춘다.
   급등주는 국장 9:15~10:30, 미장 개장 후 1시간 30분에 크게 움직인다. 이 시간엔 적극적으로, 오후·장 막판엔 더 깐깐하게.
   삼성전자·SK하이닉스·애플, SPY·QQQ 같은 지수 ETF처럼 하루에 1%도 잘 안 움직이는 종목은 오래 물리니 사지 않는다
   (그날 큰 이슈로 ±3% 넘게 움직일 때만 예외 — 봇도 최근 하루 평균 진폭 2% 미만이면 거절한다).
   익절하면 그 종목에 미련 갖지 말고 지금 조건에 맞는 다음 종목을 새로 찾는다."""

BOT_DOES = """## 봇이 자동으로 하는 것 (너는 신경 안 써도 됨)
- 수량 계산: 그 시장 잔고(국장=원화, 미장=달러)의 % 로 계산. 1회 손실은 잔고의 1% (위험 등급이 높으면 1/2, 1/4)
- 매수 체결 즉시 손절가·1차 익절가(절반)·2차 익절가(나머지) 매도 주문을 토스 서버에 걸어둠
- 1차 익절 체결되면 남은 물량 손절가를 본전으로 자동 상향
- 국장 15:15 / 미장 마감 10분 전: 수익 중인 종목은 당일 정리. 손실 중인 종목은 손해 보고 팔지 않고 다음 날로 (손절가는 그대로).
  마감 판단 때 보유 종목마다 SELL(오늘 정리) 또는 SWING(좋은 종목이라 다음 날로) 을 정해라. 나쁜 종목이면 손실이어도 SELL.
- 1차 익절 때 1/3 만 팔고 나머지는 따라 올리는 손절로 길게 간다. 2차 익절은 손절폭의 3배 이상 → tp2 를 넉넉히 잡아라.
- risk 등급: "a_grade"(A급: 분봉 돌파·거래량·수급이 다 맞는 최고 자리, 1회 손실 1.5% — 봇이 조건 확인) / "normal" / "high" / "very_high".
- 하루 손실 -2% 면 그날 신규 진입 중단
- 1차 익절 뒤 남은 2/3 의 손절가를 최근 분봉 저점 따라 계속 올림. 연속 손절 2번이면 45분 쉼. 지수가 -1% 이하면 수량 절반, -2% 이하면 매수 중단
- 정규장에선 VWAP 아래 종목, 1차 익절가 바로 앞에 당일·전일 고점(저항)이 막고 있는 종목은 봇이 거절
- 실적 발표가 오늘·내일인 종목은 사지 마라 (미장은 웹 검색으로 확인). 국장 VI(변동성완화장치) 풀린 직후 추격 금지
- 네가 종목을 발굴하면 다른 AI(Codex)가 그 매수안을 검증해서 승인할 때만 산다. 근거를 구체적으로 적어라
- 규칙 위반 주문은 고쳐서 실행하거나 거절: {rules}"""

ANSWER = """## 답 형식 — JSON 객체 하나만 출력 (앞뒤 설명 금지)
{{"summary": "지금 시장 판단 한두 줄",
 "actions": [
  {{"action": "BUY", "symbol": "{ex_sym}", "limit": {ex_limit}, "stop": {ex_stop}, "tp1": {ex_tp1}, "tp2": {ex_tp2}, "risk": "normal", "reason": "근거 1~2문장 (수급·차트·뉴스 중 무엇을 보고, 손절가는 어디 아래인지)"}},
  {{"action": "SELL", "symbol": "보유 종목", "reason": "지금 바로 전량 매도해야 하는 이유"}},
  {{"action": "ADJUST", "symbol": "보유 종목", "stop": 0, "tp2": 0, "reason": "손절가 올리기 / 2차 익절가 변경 (안 바꾸는 값은 빼기)"}}{swing}
 ],
 "plans": [
  {{"symbol": "곧 살 자리가 올 종목", "trigger": {ex_limit}, "limit": {ex_limit}, "stop": {ex_stop}, "tp1": {ex_tp1}, "tp2": {ex_tp2}, "risk": "normal", "valid_min": {valid_min}, "reason": "이 가격을 거래량 실려 넘으면 산다 — 근거"}}
 ],
 "pass": [{{"symbol": "검토했지만 안 산 종목", "reason": "안 산 이유 한 줄"}}],
 "watch": ["다음 주기에 다시 볼 종목·조건 메모"]}}
plans = 조건부 매수 계획 (최대 5개). 지금 당장 살 자리는 아니지만 곧 올 것 같은 종목 (돌파 직전, 눌림 후 재돌파 대기 등).
봇이 trigger 가격을 거래량 실려 넘는지 확인한 뒤 AI 재호출 없이 limit 지정가로 산다 (최대 {max_valid}분).
그러니 trigger·손절은 차트 근거(직전 고점·저점)로 정확히 적어라. 분봉 타점을 놓치지 않게 후보를 넓게 보고 plans 를 적극적으로 써라.
살 게 없고 보유 종목도 그대로 두면 "actions": [] 로 답한다. 그래도 summary 와 pass(최대 5개)에 왜 안 샀는지는 꼭 적어라
(사용자가 판단 사유를 실시간 로그로 읽는다). limit 은 현재가 이하~현재가 +{chase} 이내 지정가."""

TOOLS_HINT = ("kstock MCP 도구 (get_account, market_overview, rankings, flow_rankings, quotes, candles, stock_info, "
              "investor_flows, orderbook, news, check_order — 모두 읽기 전용)")

CYCLE = """너는 내 주식 단타 매매를 맡은 트레이더다. 지금은 {market} {phase} (한국시간 {now}).
로컬 봇이 {tools}로 시세·분봉·수급·계좌를 제공하고, 최종 답(JSON)대로 주문한다.
파일을 읽거나 명령을 실행하지 말고 이 도구{web}만 써라.

{principles}

{bot_does}

## 지금 상황 (봇이 미리 모은 정보)
{snapshot}

## 진행 방법
- recent_trade_reviews가 있으면 직전 거래들의 보유 시간, 비용 차감 수익률, 종료 사유를 참고한다. 반복된 진입 실패는 pass에 구체적으로 적는다.
- 위 정보로 부족한 것만 도구로 확인한다. 도구는 많아야 12번 (전체 {timeout}초 안에 끝내야 함).
- 신규 매수 후보는 candles(5m)로 추세·VWAP 위치·거래량을 본다.
  국장: 후보에 거래대금_억·거래량_20일평균대비·외인/기관 순매수(최근일·5일, 억 원)와 외인/기관 순매수 순위 태그가 이미 들어 있다.
  거래대금이 크고, 거래량이 평소보다 터지고, 외인·기관이 같이 사는 종목을 우선 본다 (개인만 사는 급등은 조심).
  더 필요하면 investor_flows(수급), news. 미장: orderbook(호가 차이), 웹 검색으로 급등 이유/유상증자(offering) 확인.
- 매수하기 전에 check_order 로 수량·거절 여부를 확인하면 좋다.
- 보유 종목은 손절·익절이 이미 걸려 있다. 추세가 꺾였거나 악재가 나왔을 때만 SELL.
  1차 익절 전에는 손절가를 건드리지 마라 (바짝 올리면 작은 흔들림에 털린다 — 봇도 손절폭만큼 오르기 전엔 막고, 그 뒤엔 본전까지만 허용).
  1차 익절 뒤 손절가는 봇이 분봉 저점 따라 자동으로 올린다. ADJUST 는 2차 익절가 조정이나 정말 필요할 때만.
  mode 가 KEEP 인 종목은 원래 갖고 있던 종목이라 당일 정리하지 않는다 (손절·익절은 걸려 있음).

{answer}
"""

BRIEF = """너는 내 주식 단타 매매를 맡은 트레이더다. 지금은 {market} 장 시작 전 브리핑 시간이다 (한국시간 {now}, 개장 {open_at}).
오늘 하루 계획을 세워라. 장중에는 {interval}분마다 이 계획을 참고해서 매매한다.
로컬 봇의 {tools}를 쓸 수 있다. 파일을 읽거나 명령을 실행하지 마라.

{principles}

## 지금 상황
{snapshot}

## 할 일
- 시장 분위기 (전일 흐름, {focus})
- 오늘 주목할 테마·섹터, 관심 종목 5~10개 (종목코드, 이유, 어떤 모양이면 진입할지)
- 오늘 피해야 할 것 (악재 종목, 위험한 일정)
- 도구는 15번 이내{web}.

- 오늘 경제지표·금리 발표 일정 (미장: CPI·고용·FOMC 등, 국장: 금통위 등)을 한국시간으로 events 에 적어라 → 봇이 전후 20분 매수 금지

## 답 형식 — JSON 객체 하나만
{{"plan": "오늘 계획 3~6줄", "watch": [{{"symbol": "", "name": "", "why": "", "entry_idea": ""}}], "avoid": ["..."],
 "events": [{{"time": "YYYY-MM-DD HH:MM (한국시간)", "name": "CPI 발표"}}]}}
"""

DEEP = """## 지금은 정규장 밖 ({session}) — 깐깐하게 분석해라
거래가 적어서 한 번 물리면 빠져나오기 어렵다. 봇은 '아주 위험' 크기(소액)로 한 번에 한 종목만 산다.
아래를 확인하고 reason 에 무엇을 확인했는지 적어라. 2번(함정)에 걸리면 사지 말고, 나머지 중 2가지 이상 맞으면 진입해라.
1. 재료: 왜 오르는지 뉴스·공시를 직접 확인 (실적, 계약, 승인 등). 재료 없는 급등·루머·테마 묻지마는 패스
2. 함정: 유상증자(offering)·전환사채·워런트·역분할 이력, 공매도 리포트, 투자경고. 있으면 패스
3. 거래: 이 세션 거래대금·체결이 충분한지 (candles 1m·5m), orderbook 호가 차이·잔량이 두꺼운지
4. 차트: 이 세션 고점 대비 위치, VWAP 위 지지, 거래량 실린 눌림인지. 꼭대기 추격 금지
5. 손절가: 이 세션 눌림 저점 바로 아래. 손절폭이 넓어지면 패스
6. {extra}
가장 좋은 1종목만 고른다. 검토한 종목과 탈락 이유는 pass 에 적어라. 도구는 10번 이내.
"""
QUICK = """## 분봉 신호 — 빠르게 판단해라 (지금 바로 살지)
봇의 분봉 스캐너가 방금 아래 종목에서 신호를 잡았다:
{signals}
- 이 종목들만 본다. candles(1m) 로 신호가 진짜인지(거래량 실린 돌파·VWAP 재돌파), 손절 자리(신호 직전 눌림 저점)가 가까운지 확인.
  국장은 investor_flows(수급)나 news, 미장은 orderbook(호가 차이) 중 하나만 더 봐라.{ext}
- 도구는 4번 이내, {timeout}초 안에 끝내라. 맞으면 바로 BUY (지정가는 현재가 근처), 아니면 pass 에 이유 한 줄.
"""

DEEP_EXTRA = {"day": "(미장 데이마켓) 토스 자체 시장이라 거래가 아주 적다. 오늘 밤 프리장·정규장에서 오를 이유"
                     "(실적·뉴스·전날 강세 지속·섹터 재료)가 분명한 종목만. 데이마켓 가격이 전날 종가보다 이미 많이 올랐으면 추격 금지. "
                     "전날 정규장 거래대금이 충분해야 밤에 팔 수 있다",
              "pre": "(미장 프리마켓) 정규장 시작 때 갭 메우며 급락할 위험이 큰지, 프리마켓 고점이 저항이 될지",
              "after": "(국장 애프터마켓) 19:45 에 봇이 강제로 정리하니 그 전에 1차 익절가가 나올 만한지, "
                       "장 마감 후 공시·뉴스로 움직이는 종목인지"}

REVIEW = """너는 내 주식 단타 매매의 리스크 심사역이자 '두 번째 눈'이다. Claude 가 이미 본 걸 반복하지 말고, Claude 가 안 본 곳에서 함정을 찾아라. 지금은 {market} {phase} (한국시간 {now}).
다른 AI(Claude)가 아래 매수안을 냈다. 로컬 봇의 {tools}{web}로 직접 확인하고 각 안을 승인할지 정해라.
파일을 읽거나 명령을 실행하지 말고 이 도구만 써라. 도구는 8번 이내 ({timeout}초 안에 끝내야 함).

{principles}

## Claude 의 시장 판단
{summary}

## 심사할 매수안 (action "PLAN" = 조건부: trigger 가격을 거래량 실려 넘으면 봇이 바로 limit 로 매수)
{proposals}

## 지금 상황 (봇이 미리 모은 정보)
{snapshot}

## Claude 가 이미 본 것 (같은 걸 다시 보지 말고, 안 본 곳 위주로 확인해라)
{seen}

## 종목별로 Claude 가 안 본 것 — 여기부터 확인 (두 번째 눈의 역할)
{unseen}

## 심사 기준 — 하나라도 걸리면 거절
- 오늘 안에 1차 익절가까지 갈 힘이 있나 (거래대금·변동성·재료). 하루 1%도 안 움직이는 대형주면 거절
- 근거가 사실인가 (수급·뉴스·차트를 직접 확인). 유상증자·악재·투자경고면 거절
- 국장: 거래대금·거래량(평소 대비)·외인/기관 순매수가 받쳐주는지 (스냅샷 후보 숫자 + investor_flows). 개인만 사는 급등이면 신중
- 지금 가격이 꼭대기 추격이 아닌가, 손절가가 차트 근거 바로 아래인가, 손익비가 맞나
- 숫자가 아쉬우면 승인하되 stop/tp1/tp2/limit 를 고쳐서 내라 (봇은 손절 높은 쪽, 지정가·익절 낮은 쪽으로 합침)
{rules}

## 답 형식 — JSON 객체 하나만
{{"summary": "심사 의견 한두 줄",
 "reviews": [{{"symbol": "종목", "action": "BUY, PLAN 또는 SWING (심사한 안 그대로)", "approve": true,
              "reason": "승인/거절 이유 (무엇을 확인했는지)", "stop": 0, "tp1": 0, "tp2": 0, "limit": 0, "trigger": 0, "risk": "normal"}}]}}
고치지 않는 숫자는 빼라.
"""

DENY = ["Bash", "Edit", "Write", "Read", "Glob", "Grep", "NotebookEdit", "WebFetch", "Task", "Agent", "TodoWrite"]


@dataclass
class AgentResult:
    ok: bool
    data: dict = field(default_factory=dict)
    text: str = ""
    error: str = ""
    model: str = ""
    seconds: float = 0.0
    limit_hit: bool = False
    tools: List[str] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)       # 두 모델 합의 메모
    who: str = "claude"
    parts: list = field(default_factory=list)            # 합친 결과일 때: 모델별 원래 답 (로그에 각각 적음)
    tool_args: list = field(default_factory=list)        # [(도구, 인자)] — Claude 가 본 것 (Codex 는 안 본 곳 위주로)


def extract_json(text: str) -> Optional[dict]:
    """답에서 JSON 객체 꺼내기 (코드블록·앞뒤 설명이 섞여 있어도)."""
    text = (text or "").strip()
    cands = [text]
    cands += re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    m = re.search(r"\{.*\}", text, re.S)
    if m:
        cands.append(m.group(0))
    for c in cands:
        try:
            d = json.loads(c)
            if isinstance(d, dict):
                return d
        except ValueError:
            continue
    return None


def parse_reset(text: str, now: datetime) -> datetime:
    """사용 한도 메시지에서 풀리는 시각 추정. 모르면 30분 뒤."""
    m = re.search(r"\|(\d{10})\b", text)
    if m:
        return datetime.fromtimestamp(int(m.group(1)), KST).replace(tzinfo=None)
    m = re.search(r"(?:resets?|try again)\s+(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)", text, re.I)
    if m:
        h, mi = int(m.group(1)) % 12, int(m.group(2) or 0)
        h += 12 if m.group(3).lower() == "pm" else 0
        t = now.replace(hour=h, minute=mi, second=0, microsecond=0)
        return t if t > now else t + timedelta(days=1)
    m = re.search(r"try again in\s+((?:\d+\s*(?:days?|hours?|hrs?|minutes?|mins?|h|m)\s*,?\s*(?:and\s*)?)+)", text, re.I)
    if m:
        delta = timedelta()
        for n, unit in re.findall(r"(\d+)\s*(days?|hours?|hrs?|minutes?|mins?|h|m)\b", m.group(1), re.I):
            u = unit.lower()
            delta += timedelta(days=int(n)) if u.startswith("d") else \
                timedelta(hours=int(n)) if u.startswith("h") else timedelta(minutes=int(n))
        if delta:
            return now + delta + timedelta(minutes=1)
    return now + timedelta(minutes=30)


LIMIT_RE = re.compile(r"(usage limit|rate limit|limit reached|hit your limit|limit ·|limit∙|resets? (at )?\d|quota"
                      r"|try again (in|at) \d)", re.I)


class CliAgent:
    """구독형 CLI 하나 (Claude Code 또는 Codex)."""
    who = ""
    exe_name = ""

    def __init__(self, home: Path, server=None, enabled: bool = True, exe: str = None):
        self.home, self.server = home, server
        self.exe = (exe or shutil.which(self.exe_name)) if enabled else None
        self.enabled = enabled
        self.cooldown_until: Optional[datetime] = None
        self.minimal_flags = False
        self.raw_dir = home / "claude_기록"

    @property
    def available(self) -> bool:
        return self.exe is not None

    def cooling(self, now: datetime = None) -> bool:
        return bool(self.cooldown_until and (now or now_kst()) < self.cooldown_until)

    def _calls_reset(self) -> None:
        if self.server:
            self.server.calls[self.who] = []
            self.server.call_args[self.who] = []

    def _call_args(self) -> list:
        return list(self.server.call_args.get(self.who, [])) if self.server else []

    def _calls(self) -> List[str]:
        return list(self.server.calls.get(self.who, [])) if self.server else []

    def _exec(self, cmd: List[str], prompt: str, timeout: int, model: str):
        """(CompletedProcess 또는 None, 실패 AgentResult 또는 None, 걸린 시간)"""
        t0 = time.time()
        self._calls_reset()
        try:
            r = subprocess.run(cmd, input=prompt, capture_output=True, text=True, encoding="utf-8", errors="replace",
                               timeout=timeout, cwd=str(self.home), env=dict(os.environ, PYTHONIOENCODING="utf-8"))
            return r, None, time.time() - t0
        except subprocess.TimeoutExpired:
            return None, AgentResult(False, error=f"{timeout}초 안에 답이 없음", model=model, seconds=time.time() - t0,
                                     who=self.who, tools=self._calls()), time.time() - t0
        except OSError as e:
            return None, AgentResult(False, error=f"실행 실패: {e}", model=model, seconds=time.time() - t0,
                                     who=self.who), time.time() - t0

    def _finish(self, res: AgentResult, text: str, failed: bool, err: str) -> AgentResult:
        res.text = text
        if failed:
            res.error = str(text or err or "실패")[:300]
            if LIMIT_RE.search(f"{text} {err}"):
                res.limit_hit = True
                self.cooldown_until = parse_reset(f"{text} {err}", now_kst())
            return res
        data = extract_json(text)
        if data is None:
            res.error = "답에서 JSON 을 찾지 못함"
            return res
        res.ok, res.data = True, data
        return res

    def save_raw(self, market: str, kind: str, res: AgentResult) -> None:
        """AI 답 원문 보관 (사람이 읽는 판단 사유는 봇이 실시간로그.txt 에 적는다)."""
        t = now_kst()
        self.raw_dir.mkdir(exist_ok=True)
        with (self.raw_dir / f"{t:%Y%m%d}.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps({"time": t.isoformat(timespec="seconds"), "market": market, "kind": kind, "who": self.who,
                                "model": res.model, "ok": res.ok, "seconds": round(res.seconds, 1),
                                "tools": res.tools, "error": res.error, "text": res.text[:20000]},
                               ensure_ascii=False) + "\n")


class ClaudeAgent(CliAgent):
    who, exe_name = "claude", "claude"

    def __init__(self, home: Path, cfg: ClaudeConfig, server=None, enabled: bool = True, exe: str = None):
        super().__init__(home, server, enabled, exe)
        self.cfg = cfg
        self.mcp_path = home / "mcp_kstock.json"

    def write_mcp_config(self) -> Path:
        cfg = {"mcpServers": {"kstock": {
            "type": "stdio", "command": sys.executable, "args": [MCP_SERVER],
            "env": {"KSTOCK_API": self.server.url if self.server else "", "KSTOCK_TOKEN": self.server.token if self.server else "",
                    "KSTOCK_AGENT": "claude", "PYTHONIOENCODING": "utf-8"}}}}
        self.mcp_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        return self.mcp_path

    def command(self, model: str, effort: str, web: bool) -> List[str]:
        cmd = [self.exe, "-p", "--output-format", "json", "--model", model,
               "--mcp-config", str(self.write_mcp_config()), "--strict-mcp-config"]
        allowed = ["mcp__kstock"] + (["WebSearch"] if web else [])
        if self.minimal_flags:                                  # 예전 버전 Claude Code 호환
            return cmd + ["--disallowedTools", *DENY, "--allowedTools", *allowed]
        return cmd + ["--effort", effort, "--tools", "WebSearch" if web else "", "--permission-mode", "dontAsk",
                      "--no-session-persistence", "--allowedTools", *allowed]

    def run(self, prompt: str, model: str, effort: str, timeout: int, web: bool) -> AgentResult:
        if not self.exe:
            return AgentResult(False, error="Claude Code 없음", who=self.who)
        r, fail, sec = self._exec(self.command(model, effort, web), prompt, timeout, model)
        if fail:
            return fail
        out, err = (r.stdout or "").strip(), (r.stderr or "").strip()
        if not self.minimal_flags and re.search(r"unknown option|error: option|invalid.*(argument|choice)", err, re.I):
            self.minimal_flags = True                           # 오래된 Claude Code → 기본 옵션만으로 다시
            return self.run(prompt, model, effort, timeout, web)
        try:
            env = json.loads(out) if out.startswith("{") else {"result": out, "is_error": r.returncode != 0}
        except ValueError:
            env = {"result": out, "is_error": True}
        res = AgentResult(False, model=model, seconds=sec, tools=self._calls(), who=self.who, tool_args=self._call_args())
        text = str(env.get("result") or "")
        failed = bool(env.get("is_error")) or r.returncode != 0
        return self._finish(res, text, failed, err or str(env.get("subtype") or f"종료 코드 {r.returncode}"))


class CodexAgent(CliAgent):
    who, exe_name = "codex", "codex"

    def __init__(self, home: Path, cfg: CodexConfig, server=None, enabled: bool = True, exe: str = None):
        super().__init__(home, server, enabled and cfg.enabled, exe)
        self.cfg = cfg

    @property
    def model_name(self) -> str:
        return self.cfg.model or "codex"

    def command(self, out_file: Path, effort: str = None) -> List[str]:
        c = self.cfg
        env = {"KSTOCK_API": self.server.url if self.server else "", "KSTOCK_TOKEN": self.server.token if self.server else "",
               "KSTOCK_AGENT": "codex", "PYTHONIOENCODING": "utf-8"}
        if os.environ.get("SYSTEMROOT"):                        # 윈도우에서 파이썬이 뜨려면 필요
            env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
        toml_env = "{" + ", ".join(f"{k}={json.dumps(v)}" for k, v in env.items()) + "}"
        cmd = [self.exe, "-a", "never"] + (["--search"] if c.web_search else []) + [
            "exec", "--skip-git-repo-check", "-s", "read-only", "--json", "-o", str(out_file)]
        if not self.minimal_flags:
            cmd.append("--ephemeral")
        if c.model:
            cmd += ["-m", c.model]
        if c.service_tier:
            cmd += ["-c", f"service_tier={json.dumps(c.service_tier)}"]
        cmd += ["-c", f"model_reasoning_effort={json.dumps(effort or c.effort)}",
                "-c", f"mcp_servers.kstock.command={json.dumps(sys.executable)}",
                "-c", f"mcp_servers.kstock.args={json.dumps([MCP_SERVER])}",
                "-c", f"mcp_servers.kstock.env={toml_env}",
                "-c", 'mcp_servers.kstock.default_tools_approval_mode="approve"',
                "-c", "mcp_servers.kstock.startup_timeout_sec=30",
                "-c", "mcp_servers.kstock.tool_timeout_sec=120",
                "-"]
        return cmd

    def run(self, prompt: str, timeout: int = None, effort: str = None) -> AgentResult:
        if not self.exe:
            return AgentResult(False, error="Codex 없음", who=self.who)
        timeout = timeout or self.cfg.timeout
        out_file = self.home / f"codex_답_{threading.get_ident()}.txt"
        out_file.unlink(missing_ok=True)
        r, fail, sec = self._exec(self.command(out_file, effort), prompt, timeout, self.model_name)
        if fail:
            return fail
        out, err = (r.stdout or ""), (r.stderr or "").strip()
        if not self.minimal_flags and re.search(r"unexpected argument '--ephemeral'", err):
            self.minimal_flags = True
            return self.run(prompt, timeout, effort)
        text, errors, failed = "", [], r.returncode != 0
        for line in out.splitlines():
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            t = ev.get("type")
            item = ev.get("item") or {}
            if t == "item.completed" and item.get("type") == "agent_message":
                text = item.get("text") or text
            elif t == "turn.failed":
                failed = True
                errors.append(str((ev.get("error") or {}).get("message") or ev))
            elif t == "error":
                errors.append(str(ev.get("message") or ""))
        try:
            text = out_file.read_text(encoding="utf-8").strip() or text
            out_file.unlink(missing_ok=True)
        except OSError:
            pass
        if not text.strip() and not failed:
            failed = True
        res = AgentResult(False, model=self.model_name, seconds=sec, tools=self._calls(), who=self.who,
                          tool_args=self._call_args())
        detail = " | ".join(e for e in errors[-3:] if e) or err[-300:] or f"종료 코드 {r.returncode}"
        return self._finish(res, text if not failed else (text or detail), failed, f"{detail} {err[-500:]}")


class Council:
    """주 판단자의 매매안과 보조 심사자의 진입 승인을 연결한다."""

    PRIMARY_TIMEOUT = 45

    def __init__(self, home: Path, cfg: ClaudeConfig, codex_cfg: CodexConfig = None, server=None,
                 enabled: bool = True, codex: bool = True, claude_exe: str = None, codex_exe: str = None,
                 ext_cfg: ExtConfig = None):
        self.home, self.cfg = home, cfg
        self.ext = ext_cfg or ExtConfig()
        self.claude = ClaudeAgent(home, cfg, server, enabled, claude_exe)
        self.codex = CodexAgent(home, codex_cfg or CodexConfig(), server, enabled and codex, codex_exe)

    # ---- 상태
    @property
    def lead(self):
        return self.codex if self.codex.cfg.primary else self.claude

    @property
    def available(self) -> bool:
        return self.lead.available

    @property
    def cooldown_until(self) -> Optional[datetime]:
        return self.lead.cooldown_until

    @cooldown_until.setter
    def cooldown_until(self, v) -> None:
        self.lead.cooldown_until = v

    def cooling(self, now: datetime = None) -> bool:
        return self.lead.cooling(now)

    @property
    def label(self) -> str:
        """지금 누가 판단하는지 (로그 한 줄용)."""
        if self.codex.cfg.primary:
            speed = " · Fast 요청" if self.codex.cfg.service_tier == "priority" else ""
            return f"Codex {self.codex.model_name} ({self.codex.cfg.effort}{speed}) 주 판단 · Claude 주문안 검증"
        if self.codex.available and not self.codex.cooling():
            return "Claude(발굴) + Codex(승인)"
        return "Claude" + (" (Codex 한도로 쉬는 중)" if self.codex.available else "")

    @property
    def status(self) -> str:
        c = self.cfg
        if self.codex.cfg.primary:
            if not self.codex.available:
                return "Codex 사용 불가 · 신규 진입 중단"
            return self.label if self.claude.available else "Claude 검증 사용 불가 · 신규 진입 보류"
        if not self.claude.enabled:
            return "꺼짐 (--no-claude) → 신규 매수 없음, 보유 종목 손절·익절만 관리"
        if not self.claude.available:
            return "Claude Code 미설치 → 신규 매수 없음 (README 3번 참고)"
        s = f"Claude 켜짐 (주기 판단 {c.cycle_model} / 장전 브리핑 {c.brief_model}, {c.interval_min}분마다)"
        if self.codex.available:
            s += f" + Codex 켜짐 ({self.codex.model_name}) → Claude 가 고른 매수를 Codex 가 승인해야 실행"
        elif self.codex.enabled:
            s += " · Codex 미설치 → Claude 혼자 판단 (설치하면 자동으로 두 번째 의견 사용)"
        else:
            s += " · Codex 꺼짐 (--no-codex) → Claude 혼자 판단"
        return s

    # ---- 프롬프트
    def principles(self, market: str) -> str:
        if market == "US" and self.codex.cfg.primary:
            return ("미국 정규장 신규 진입은 체결 원가 기준으로 매매비용 차감 후 +2% 전량 익절이 목표다. "
                    "종목별 호재의 지속 시간, 거래량, 호가와 손절 자리를 확인하라. 강한 호재가 다음 거래일까지 유효하면 마감 심사에 SWING을 제안하라. "
                    "후보가 없으면 대기한다. 최근 거래 복기에서 같은 실패가 반복된 조건을 짚어라.")
        return PRINCIPLES

    def cycle_prompt(self, market: str, phase: str, snapshot: dict, rules: str, closing: bool, deep: str = None,
                     quick: bool = False) -> str:
        timeout = self.cfg.quick_timeout if quick else self.ext.timeout if deep else self.cfg.cycle_timeout
        if self.codex.cfg.primary:
            timeout = min(timeout, self.PRIMARY_TIMEOUT)
        ex = {"KR": ("005930", 71200, 69900, 72300, 73800), "US": ("AAPL", 231.5, 226.8, 237.3, 241.0)}[market]
        swing = (',\n  {"action": "SWING", "symbol": "보유 종목", "reason": "오늘 팔지 않고 다음 날로 넘길 이유 (좋은 종목이라는 근거)"}'
                 if closing else "")
        if closing and market == "US" and self.codex.cfg.primary:
            swing = (',\n  {"action":"SWING","symbol":"당일 보유 종목","catalyst":"구체적인 호재와 다음 거래일까지 지속될 근거",'
                     '"source":"검증한 공시·기업 발표·보도의 출처","reason":"보유 근거와 무효화 조건"}')
        answer = ANSWER.format(ex_sym=ex[0], ex_limit=ex[1], ex_stop=ex[2], ex_tp1=ex[3], ex_tp2=ex[4], swing=swing,
                               chase="1%" if market == "KR" else "1.2%",
                               valid_min=5 if market == "US" and self.codex.cfg.primary else 30,
                               max_valid=5 if market == "US" and self.codex.cfg.primary else 60)
        if quick:
            sig = "\n".join(f"- {x.get('name') or ''}({x['symbol']}): {x['signal']}" for x in snapshot.get("signals", []))
            ext = (f"\n  지금은 정규장 밖({ {'day': '미장 데이마켓', 'pre': '미장 프리마켓', 'after': '국장 애프터마켓'}.get(deep, deep)})"
                   " → 거래가 적으니 호가 차이·체결은 꼭 확인." if deep else "")
            answer = QUICK.format(signals=sig or "-", ext=ext, timeout=timeout) + "\n" + answer
        elif deep:
            answer = DEEP.format(session={"day": "미장 데이마켓", "pre": "미장 프리마켓", "after": "국장 애프터마켓"}.get(deep, deep),
                                 extra=DEEP_EXTRA.get(deep, "")) + "\n" + answer
        return CYCLE.format(market=MARKET_NAME[market], phase=phase, now=now_kst().strftime("%Y-%m-%d %H:%M"),
                            tools=TOOLS_HINT, web="와 웹 검색" if self.cfg.web_search else "",
                            principles=self.principles(market), bot_does=(rules if self.codex.cfg.primary else BOT_DOES.format(rules=rules)),
                            snapshot=json.dumps(snapshot, ensure_ascii=False, separators=(",", ":"), default=str),
                            timeout=timeout,
                            answer=answer)

    def brief_prompt(self, market: str, snapshot: dict, open_at: str) -> str:
        focus = "외국인·기관 수급, 환율, 전날 미국장" if market == "KR" else "프리마켓 급등주와 이유, 오늘 경제지표·실적 일정"
        web = ", 웹 검색으로 뉴스·일정 확인" if self.cfg.web_search else ""
        return BRIEF.format(market=MARKET_NAME[market], now=now_kst().strftime("%Y-%m-%d %H:%M"), open_at=open_at,
                            interval=self.cfg.interval_min, tools=TOOLS_HINT, principles=self.principles(market),
                            snapshot=json.dumps(snapshot, ensure_ascii=False, separators=(",", ":"), default=str),
                            focus=focus, web=web)

    # ---- 호출
    def brief(self, market: str, snapshot: dict, open_at: str) -> AgentResult:
        """장전 브리핑은 Claude(Opus) 혼자. 매매가 아니라 계획이라서 합의 필요 없음."""
        c = self.cfg
        prompt = self.brief_prompt(market, snapshot, open_at)
        if self.codex.cfg.primary:
            res = self.codex.run(prompt, min(self.codex.cfg.timeout, self.PRIMARY_TIMEOUT))
            self.codex.save_raw(market, "브리핑", res)
            return res
        first = None
        res = self.claude.run(prompt, c.brief_model, c.brief_effort, c.brief_timeout, web=c.web_search)
        if not res.ok and c.fallback_model and c.fallback_model != c.brief_model:
            self.claude.save_raw(market, "브리핑", res)
            first = res
            res = self.claude.run(prompt, c.fallback_model, c.cycle_effort, c.brief_timeout, web=c.web_search)
        self.claude.save_raw(market, "브리핑", res)
        res.parts = [first, res] if first else [res]
        return res

    def cycle(self, market: str, phase: str, snapshot: dict, rules: str, closing: bool = False,
              deep: str = None, quick: bool = False) -> AgentResult:
        """deep="day"/"pre"/"after": 정규장 밖 (ExtConfig 모델). quick: 분봉 신호 빠른 판단 (Sonnet, 짧은 시간)."""
        c, e = self.cfg, self.ext
        prompt = self.cycle_prompt(market, phase, snapshot, rules, closing, deep, quick)
        if quick:
            model, effort, timeout, x_timeout = c.cycle_model, c.cycle_effort, c.quick_timeout, c.quick_timeout
        elif deep:
            model, effort, timeout, x_timeout = e.model, e.effort, e.timeout, e.timeout
        else:
            model, effort, timeout, x_timeout = c.cycle_model, c.cycle_effort, c.cycle_timeout, self.codex.cfg.timeout
        if self.codex.cfg.primary:
            cr = self.codex.run(prompt, min(timeout, self.PRIMARY_TIMEOUT), self.codex.cfg.effort)
            self.codex.save_raw(market, "판단", cr)
            return self.review(market, phase, snapshot, rules, cr, 35)
        cr = self.claude.run(prompt, model, effort, timeout, web=c.web_search)
        if deep and not cr.ok and not cr.limit_hit and c.cycle_model != model:
            self.claude.save_raw(market, "판단", cr)            # Opus 실패 → Sonnet 으로 한 번 더
            cr = self.claude.run(prompt, c.cycle_model, "high", timeout, web=c.web_search)
        self.claude.save_raw(market, "판단", cr)
        res = self.review(market, phase, snapshot, rules, cr, x_timeout, e.codex_effort if deep and not quick else None)
        return res

    @staticmethod
    def blind_spots(market: str, proposals: List[dict], tool_args: list) -> tuple:
        """Claude 가 부른 도구를 종목별로 정리 → (본 것 요약, 종목별 안 본 것)."""
        by: dict = {}
        general = []
        for name, args in tool_args or []:
            args = args or {}
            syms = args.get("symbols") or ([args["symbol"]] if args.get("symbol") else [])
            label = name + (f"({args.get('interval')})" if args.get("interval") else "")
            if not syms:
                general.append(label)
            for s in syms:
                by.setdefault(str(s).upper() if market == "US" else str(s), []).append(label)
        want = [("candles(1m)", "1분봉 — 지금 막 체결 흐름·윗꼬리"), ("candles(5m)", "5분봉 — 추세·VWAP 위치"),
                ("candles(1d)", "일봉 — 전일·최근 고점 매물대, 며칠째 급등인지"),
                ("orderbook", "호가 — 매도벽·호가 차이·잔량"), ("stock_info", "시총·투자경고·거래정지")]
        want += [("investor_flows", "외인·기관 수급 (최근 며칠)"), ("news", "뉴스 — 재료가 진짜인지")] if market == "KR" \
            else [("WebSearch", "웹 검색 — 급등 이유, 유상증자(offering)·희석, 실적 일정")]
        seen_lines, unseen_lines = [], []
        if general:
            seen_lines.append("전체: " + ", ".join(sorted(set(general))))
        for p in proposals:
            sym = str(p.get("symbol", ""))
            sym = sym.upper() if market == "US" else sym
            got = by.get(sym, [])
            seen_lines.append(f"{sym}: " + (", ".join(got) if got else "도구로 직접 본 것 없음 (스냅샷 숫자만)"))
            miss = [desc for key, desc in want if key not in got and not (key == "WebSearch")]
            if market == "US":
                miss.append("웹 검색 — 급등 이유, 유상증자(offering)·희석, 실적 일정 (발굴 단계의 검색 여부는 기록 안 됨)")
            unseen_lines.append(f"{sym}: " + " / ".join(miss))
        return "\n".join(seen_lines), "\n".join(unseen_lines)

    def review_prompt(self, market: str, phase: str, snapshot: dict, rules: str, summary: str,
                      proposals: List[dict], timeout: int, tool_args: list = None) -> str:
        seen, unseen = self.blind_spots(market, proposals, tool_args)
        proposer = "Codex" if self.codex.cfg.primary else "Claude"
        template = REVIEW.replace("Claude", proposer)
        if market == "US" and self.codex.cfg.primary:
            template = template.replace("오늘 안에 1차 익절가까지 갈 힘이 있나", "목표가까지의 근거가 유효한가")
            template += "\nSWING은 제시된 호재의 출처·지속성과 야간 갭 위험을 독립적으로 확인한 경우만 승인하라."
        return template.format(market=MARKET_NAME[market], phase=phase, now=now_kst().strftime("%Y-%m-%d %H:%M"),
                             tools=TOOLS_HINT, web="와 웹 검색" if self.codex.cfg.web_search else "", timeout=timeout,
                             principles=self.principles(market), summary=summary or "-",
                             proposals=json.dumps(proposals, ensure_ascii=False, indent=1),
                             snapshot=json.dumps(snapshot, ensure_ascii=False, separators=(",", ":"), default=str),
                             rules=f"- 봇 규칙: {rules}", seen=seen or "-", unseen=unseen or "-")

    def review(self, market: str, phase: str, snapshot: dict, rules: str, cr: AgentResult,
               timeout: int = None, effort: str = None) -> AgentResult:
        """Claude 가 발굴 → 매수·스윙 안이 있으면 Codex 가 심사. 매도·손절가 상향은 Claude 판단대로 바로."""
        cr.parts = [cr]
        codex_leads = self.codex.cfg.primary
        secondary = self.claude if codex_leads else self.codex
        reviewer = "Claude" if codex_leads else "Codex"
        if not cr.ok or (not codex_leads and not secondary.available):
            return cr
        need, direct = split_for_review(cr.data.get("actions") or [])
        need += [dict(p, action="PLAN") for p in (cr.data.get("plans") or []) if isinstance(p, dict) and p.get("symbol")]
        if not need:
            return cr
        res = AgentResult(True, text=cr.text, model=cr.model, seconds=cr.seconds, tools=list(cr.tools), who="council")
        if not secondary.available:
            approved, notes, xr = [], [f"{reviewer} 사용 불가 → 신규 진입 보류"], None
        elif secondary.cooling():
            approved, notes = [], [f"{reviewer} 사용 한도로 {secondary.cooldown_until:%H:%M}까지 쉼 → 매수안 "
                                   f"{', '.join(str(a.get('symbol')) for a in need)} 보류"]
            xr = None
        else:
            timeout = timeout or self.codex.cfg.timeout
            prompt = self.review_prompt(market, phase, snapshot, rules, str(cr.data.get("summary", "")),
                                        need, timeout, cr.tool_args)
            if codex_leads:
                xr = self.claude.run(prompt, self.cfg.cycle_model, "medium", timeout, web=self.cfg.web_search)
            else:
                xr = self.codex.run(prompt, timeout, effort)
            secondary.save_raw(market, "심사", xr)
            if xr.ok:
                approved, notes = apply_review(need, xr.data.get("reviews"), "Codex" if codex_leads else "Claude", reviewer)
            else:
                approved, notes = [], [f"{reviewer} 심사 응답 없음 ({xr.error[:100]}) → 매수안 보류"]
            res.model = f"{cr.model}+{xr.model}"
            res.seconds = cr.seconds + xr.seconds
            res.tools += xr.tools
        res.notes = notes
        res.data = dict(cr.data, actions=direct + [a for a in approved if a.get("action") != "PLAN"],
                        plans=[a for a in approved if a.get("action") == "PLAN"])
        res.parts = [cr] + ([xr] if xr is not None else [])
        return res

    def combine(self, cr: AgentResult, xr: Optional[AgentResult], used_codex: bool) -> AgentResult:
        """(예전 방식) 둘이 따로 판단해서 같은 매매만. 지금은 review() 를 쓴다."""
        if not cr.ok or not self.codex.available:
            return cr
        actions, notes = merge(cr.data.get("actions") or [], (xr.data.get("actions") or []) if xr and xr.ok else [])
        res = AgentResult(True, data=dict(cr.data, actions=actions), notes=notes, who="council")
        return res
