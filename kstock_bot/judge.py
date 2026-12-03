"""Claude 판단 모듈 — API 키 없이 Claude Pro 구독의 Claude Code 를 사용.

PC에 Claude Code 를 설치하고 한 번 로그인해 두면, 봇이 `claude -p` 를 화면 없이 실행해서
진입 후보를 승인/거절 받는다. 추가 요금 없음 (Pro 사용 한도에서 차감).

원칙
- 손절·익절은 절대 Claude 를 기다리지 않는다 (봇이 즉시 처리).
- Claude 는 '나쁜 신호 거르기' 역할만. 응답이 없거나 실패하면 규칙대로 진행한다.
- 모든 판단은 claude_판단.txt 에 남겨서 나중에 '승인한 것 vs 거절한 것' 성과를 비교한다.
"""
import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Dict, List

from .models import Signal
from .net import now_kst

PROMPT = """너는 한국 주식 단기매매 봇의 '위험 검토자'다. 규칙 기반 엔진이 아래 진입 후보를 골랐다.
네 역할은 명백한 위험이 있는 후보만 거절하는 것이다. 확실한 문제가 없으면 승인한다.

거절해야 하는 예:
- 최근 뉴스에 악재: 유상증자, 전환사채(CB)/BW 발행, 횡령·배임, 소송, 감사의견, 상장폐지·거래정지 우려, 실적 쇼크, 임상 실패, 대주주 블록딜
- 투자경고/투자위험/단기과열 지정, 테마성 급등 직후의 과열
- 외국인·기관이 며칠 연속 대량 순매도 중인데 개인만 사는 모양
- 지수가 급락 중(-1.5% 이하)인데 개별 종목만 무리하게 오르는 경우

도구를 쓰지 말고 아래 정보만으로 판단하라. 응답은 설명 없이 JSON 한 개만 출력:
{{"decisions": [{{"code": "종목코드", "approve": true, "reason": "한 줄 이유"}}]}}

[시장] {market}
[후보]
{candidates}
"""


class ClaudeJudge:
    def __init__(self, home: Path, model: str = "sonnet", timeout: int = 120, enabled: bool = True):
        self.home, self.model, self.timeout = home, model, timeout
        self.exe = shutil.which("claude") if enabled else None
        self.log = home / "claude_판단.txt"
        self.status = "꺼짐 (--no-claude)" if not enabled else (
            f"켜짐 ({self.model})" if self.exe else "Claude Code 미설치 → 규칙만 사용")

    @property
    def available(self) -> bool:
        return self.exe is not None

    def review(self, signals: List[Signal], market: str, context: Dict[str, dict]) -> Dict[str, tuple]:
        """{code: (approve, reason)}. 실패하면 전부 (True, '판단 실패 → 규칙대로')."""
        fallback = {s.code: (True, "Claude 응답 없음 → 규칙대로 진행") for s in signals}
        if not self.exe or not signals:
            return fallback
        lines = []
        for s in signals:
            ctx = context.get(s.code, {})
            lines.append(json.dumps({
                "code": s.code, "name": s.name, "setup": s.setup, "price": s.price,
                "entry": [s.entry_low, s.entry_high], "stop": s.stop, "tp1": s.tp1, "tp2": s.tp2,
                "engine_reason": s.reason, "flows_5d(주, 외국인/기관 순매수)": ctx.get("flows"),
                "warnings": ctx.get("warnings"), "news_24h": ctx.get("news"),
                "daily_5d(종가)": ctx.get("closes"),
            }, ensure_ascii=False))
        prompt = PROMPT.format(market=market, candidates="\n".join(lines))
        try:
            r = subprocess.run([self.exe, "-p", "--output-format", "json", "--model", self.model],
                               input=prompt, capture_output=True, text=True, encoding="utf-8",
                               timeout=self.timeout, cwd=str(self.home))
            out = r.stdout.strip()
            text = json.loads(out).get("result", "") if out.startswith("{") else out
            m = re.search(r"\{.*\}", text, re.S)
            data = json.loads(m.group(0)) if m else {}
            result = dict(fallback)
            for d in data.get("decisions", []):
                code = str(d.get("code", "")).strip()
                code = code.zfill(6) if code.isdigit() else code
                if code in result:
                    result[code] = (bool(d.get("approve", True)), str(d.get("reason", ""))[:200])
            self._log(signals, result, ok=True)
            return result
        except Exception as e:   # 타임아웃, 한도 초과, 로그인 만료 등 → 규칙대로
            self._log(signals, fallback, ok=False, err=str(e)[:200])
            return fallback

    def _log(self, signals, result, ok: bool, err: str = "") -> None:
        t = now_kst().strftime("%Y-%m-%d %H:%M")
        with self.log.open("a", encoding="utf-8") as f:
            if not ok:
                f.write(f"{t}  [Claude 실패: {err}] 규칙대로 진행\n")
            for s in signals:
                ok_, why = result[s.code]
                f.write(f"{t}  {'승인' if ok_ else '거절'}  {s.name}({s.code}) {s.setup} @ {s.price:,.0f}  | {why}\n")
