"""국장 매매 봇 실행.

  python -m kstock_bot --test              모의투자: 토스 실시간 시세 + 가짜돈 300만원 (실제 주문 없음)
  python -m kstock_bot                     실거래: 토스증권 실제 계좌로 주문 (시작할 때 확인 입력 필요)
  python -m kstock_bot --demo              키 없이 가짜 데이터로 하루 흐름만 시연

  python -m kstock_bot check               처음 한 번: 토스 키·허용 IP·계좌·Claude 연결 점검
  python -m kstock_bot status [--test]     잔고·손익 보기 (잔고.txt 내용 출력)
  python -m kstock_bot collect             오늘 1분봉 저장 (봇이 매일 15:50에 자동 실행)
  python -m kstock_bot backfill --days 250 --top 200
                                           과거 1분봉 받기 (거래대금 상위 200종목, 백테스트용)

옵션
  --no-claude      Claude 판단 끄기 (규칙만 사용)
  --reset          (--test 전용) 가짜돈 300만원으로 처음부터 다시 시작
  --home 폴더      기록 저장 폴더 (기본: 사용자 폴더/kstock_bot_data)
"""
import argparse
import os
import shutil
import sys
import tempfile
from datetime import datetime
from pathlib import Path

from .config import Config


def _utf8_console() -> None:
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")   # 윈도우 콘솔에서 이모지/한글 깨짐 방지
        except Exception:
            pass


def _load_env_file() -> None:
    """프로젝트 폴더의 .env (KEY=VALUE) 를 환경변수로 읽음. 이미 설정된 환경변수가 우선."""
    for path in (Path.cwd() / ".env", Path(__file__).resolve().parents[1] / ".env"):
        if path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
            return


def _toss():
    from .toss import TossClient, TossMarket
    cid, sec = os.environ.get("TOSS_CLIENT_ID"), os.environ.get("TOSS_CLIENT_SECRET")
    if not cid or not sec:
        raise SystemExit("토스 API 키가 없습니다. .env 파일에 TOSS_CLIENT_ID / TOSS_CLIENT_SECRET 를 넣어주세요 "
                         "(README의 '토스 API 키 준비' 참고). 키 없이 동작만 보려면 --demo")
    seq = os.environ.get("TOSS_ACCOUNT_SEQ")
    client = TossClient(cid, sec, int(seq) if seq else None)
    return client, TossMarket(client)


def _confirm_real(cfg: Config) -> None:
    print("=" * 60)
    print("⚠️  실거래 모드: 토스증권 실제 계좌에서 실제 돈으로 주문합니다.")
    print(f"   자금 기준 {cfg.risk.capital:,}원 · 1회 최대 손실 약 {cfg.risk.capital * cfg.risk.risk_per_trade:,.0f}원"
          f" · 하루 손실 한도 {cfg.risk.capital * cfg.risk.daily_loss_limit:,.0f}원")
    print("   봇이 산 종목만 관리하며, 기존에 갖고 계신 종목은 건드리지 않습니다.")
    print("   모의투자로 먼저 확인하려면 Ctrl+C 후 --test 로 실행하세요.")
    print("=" * 60)
    if input("계속하려면 '실거래' 라고 입력하세요: ").strip() != "실거래":
        raise SystemExit("취소했습니다.")


def run_demo(cfg: Config) -> None:
    from .bot import Bot
    from .broker import PaperBroker
    from .data import DemoMarket
    from .judge import ClaudeJudge
    home = Path(tempfile.mkdtemp(prefix="kstock_demo_")) / "test"
    now = datetime.now().replace(hour=10, minute=0, second=0, microsecond=0)
    market = DemoMarket(now=now)
    bot = Bot(market, PaperBroker(market, home, cfg.risk.capital), cfg, home, ClaudeJudge(home, enabled=False),
              title="데모 (가짜 데이터)")
    bot.premarket()
    bot.scan()
    bot.monitor()
    bot.swing_check()
    bot.summary()
    print(f"\n데모 기록 폴더: {home}  (잔고.txt / 거래내역.txt)")


def run_check(client, market, cfg: Config, home: Path) -> None:
    from .judge import ClaudeJudge
    from .net import now_kst
    from .toss import TossBroker

    def step(name, fn):
        try:
            print(f"  ✅ {name}: {fn()}")
            return True
        except Exception as e:
            print(f"  ❌ {name}: {e}")
            return False

    print(f"점검 ({now_kst():%Y-%m-%d %H:%M} KST)")
    ok = step("토큰 발급 (키·허용 IP)", lambda: "성공" if client.token() else "실패")
    if ok:
        step("시세", lambda: f"삼성전자 현재가 {market.last_price('005930'):,.0f}원")
        step("지수", lambda: f"KOSPI {market.index_change('KOSPI'):+.2%}")
        step("1분봉", lambda: f"오늘 {len(market.minute_raw('005930'))}개")
        step("오늘 장 열림", lambda: "예" if market.is_open_day() else "휴장")
        step("계좌", lambda: f"accountSeq {client.account()}")
        b = TossBroker(client, market)
        step("매수 가능 금액 (실거래용)", lambda: f"{b.cash():,.0f}원")
    j = ClaudeJudge(home, model=cfg.claude_model)
    print(f"  {'✅' if j.available else '⚠️'} Claude 판단: {j.status}")
    if j.available:
        import subprocess
        try:
            r = subprocess.run([j.exe, "-p", "--model", cfg.claude_model], input="'OK' 두 글자만 답해", capture_output=True,
                               text=True, encoding="utf-8", timeout=90)
            print(f"     응답: {r.stdout.strip()[:60] or r.stderr.strip()[:120]}")
        except Exception as e:
            print(f"     응답 실패: {e} (claude 에 로그인했는지 확인: 터미널에서 claude 실행)")


def main() -> None:
    _utf8_console()
    _load_env_file()
    ap = argparse.ArgumentParser(description="국장 매매 봇")
    ap.add_argument("command", nargs="?", default="run", choices=["run", "check", "status", "collect", "backfill"])
    ap.add_argument("--test", action="store_true", help="모의투자 (가짜돈 300만원, 실제 주문 없음)")
    ap.add_argument("--demo", action="store_true", help="키 없이 가짜 데이터로 시연")
    ap.add_argument("--no-claude", action="store_true", help="Claude 판단 끄기")
    ap.add_argument("--reset", action="store_true", help="모의투자 기록 초기화")
    ap.add_argument("--days", type=int, default=250, help="backfill 일수")
    ap.add_argument("--top", type=int, default=200, help="collect/backfill 대상: 거래대금 상위 몇 종목")
    ap.add_argument("--home", default=str(Path.home() / "kstock_bot_data"))
    args = ap.parse_args()
    cfg = Config()

    if args.demo:
        return run_demo(cfg)

    root = Path(args.home)
    home = root / ("test" if args.test else "real")
    home.mkdir(parents=True, exist_ok=True)

    if args.command == "status":
        f = home / "잔고.txt"
        print(f.read_text(encoding="utf-8") if f.exists() else f"아직 기록이 없습니다 ({f})")
        return

    if args.reset:
        if not args.test:
            raise SystemExit("--reset 은 --test 와 함께만 쓸 수 있습니다 (실거래 기록은 지우지 않음)")
        backup = root / f"test_backup_{datetime.now():%Y%m%d_%H%M%S}"
        shutil.move(str(home), str(backup))
        home.mkdir(parents=True)
        print(f"모의투자 기록을 {backup} 로 옮기고 300만원으로 새로 시작합니다.")

    client, market = _toss()

    if args.command == "check":
        return run_check(client, market, cfg, home)

    if args.command in ("collect", "backfill"):
        from .collector import backfill, collect_day, liquid_codes
        print("종목 목록·거래대금 확인 중 (몇 분 걸림)...")
        codes = liquid_codes(market, [s.code for s in market.universe() if s.tradable], args.top)
        if args.command == "collect":
            n = collect_day(market, codes, root)
            print(f"오늘 분봉 {n}/{len(codes)}종목 저장 → {root / 'minute'}")
        else:
            backfill(market, codes, root, args.days)
        return

    from .bot import Bot
    from .judge import ClaudeJudge
    judge = ClaudeJudge(home, model=cfg.claude_model, timeout=cfg.claude_timeout, enabled=not args.no_claude)
    if args.test:
        from .broker import PaperBroker
        broker = PaperBroker(market, home, cfg.risk.capital)
    else:
        from .toss import TossBroker
        _confirm_real(cfg)
        broker = TossBroker(client, market)
    try:
        Bot(market, broker, cfg, home, judge).run_forever()
    except KeyboardInterrupt:
        print("\n종료합니다. 보유 종목은 다음 실행 때 이어서 관리합니다.")


if __name__ == "__main__":
    main()
