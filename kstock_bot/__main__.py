"""국장·미장 매매 봇 실행.

  python -m kstock_bot --test              모의투자: 토스 실시간 시세 + 가짜돈 (원화 200만 → 국장, 100만원어치 달러 → 미장)
  python -m kstock_bot                     실거래: 토스증권 실제 계좌 (원화 잔고 → 국장, 달러 잔고 → 미장)
  python -m kstock_bot --demo              키 없이 가짜 데이터로 하루 흐름 시연 (몇 초)

  python -m kstock_bot check               처음 한 번: 토스 키·계좌·미장 시세·Claude·Codex 연결 점검
  python -m kstock_bot status [--test]     잔고·손익 보기 (잔고.txt 내용 출력)
  python -m kstock_bot log [--test]        실시간 로그를 흘러가는 화면으로 보기 (봇과 다른 창에서, Ctrl+C 로 닫기)
  python -m kstock_bot export [--test] [--days 14]
                                           분석용 zip 만들기 (매매일지·로그·AI 답·설정·승률 요약) → Claude 에게 주면 분석·고도화
  python -m kstock_bot collect             오늘 국장 1분봉 저장 (봇이 매일 자동 실행)
  python -m kstock_bot backfill --days 250 --top 200
                                           과거 1분봉 받기 (백테스트용)

옵션
  --market kr|us|all   어느 시장을 돌릴지 (기본 all)
  --interval 분        정기 판단 주기 (기본 15분)
  --no-claude          판단 끄기 (신규 매수 없음, 보유 종목 손절·익절만 관리)
  --no-codex           Codex 끄기 (기본 초단타 신규 진입 보류, --runner 에서는 Claude 단독)
  --runner             초단타 모드(기본) 대신 이익을 길게 가져가는 모드 (1/3 익절·3R·동시 4종목)
  --no-ext             미장 프리마켓·국장 애프터마켓 매매 끄기 (기본은 켜짐: 한 번에 1종목, 소액, Opus 로 깊게 분석)
  --adopt              원래 갖고 있던(봇이 안 산) 종목도 봇이 손절·익절 걸고 관리
  --reset              (--test 전용) 가짜돈으로 처음부터 다시 시작
  --home 폴더          기록 저장 폴더 (기본: 사용자 폴더/kstock_bot_data)

껐다 켜도 이어서 진행한다: 실제(모의) 잔고·보유를 확인하고, 꺼져 있던 동안 체결된 손절·익절을 반영하고,
토스 서버에 손절·익절 주문이 살아 있는지 확인해서 없으면 다시 건다.
"""
import argparse
import os
import shutil
import sys
import tempfile
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from .config import Config


@contextmanager
def _run_lock(home: Path):
    """Hold an OS lock for this trading directory until the process exits."""
    with (home / "run.lock").open("a+b") as handle:
        try:
            if os.name == "nt":
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as err:
            raise SystemExit(f"실행 잠금 획득 실패 ({home}). 같은 기록 폴더의 실행 중인 봇을 확인하세요: {err}") from None
        yield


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


def _confirm_real(cfg: Config, broker) -> None:
    from .px import money
    print("=" * 64)
    print("⚠️  실거래 모드: 토스증권 실제 계좌에서 실제 돈으로 주문합니다.")
    for mk in cfg.markets:
        s = cfg.sleeve(mk)
        cur = "KRW" if mk == "KR" else "USD"
        try:
            cash = broker.cash(mk)
        except Exception as e:
            print(f"   {mk}: 잔고 조회 실패 ({e})")
            continue
        b = cash * s.use_pct
        print(f"   {'국장(원화)' if mk == 'KR' else '미장(달러)'} 주문 가능 {money(cur, cash)} → 운용 {money(cur, b)}"
              f" · 1회 손실 예산 약 {money(cur, b * s.risk_per_trade)} · 하루 손실 한도 {money(cur, b * s.daily_loss_limit)}")
    print("   미장은 달러 잔고로만 삽니다 (자동 환전 안 함 → 토스 앱에서 미리 달러로 바꿔두세요).")
    print("   봇이 산 종목만 관리합니다. 원래 갖고 있던 종목은 --adopt 를 줘야만 손절·익절을 겁니다.")
    print("   모의투자로 먼저 확인하려면 Ctrl+C 후 --test 로 실행하세요.")
    print("=" * 64)
    if input("계속하려면 '실거래' 라고 입력하세요: ").strip() != "실거래":
        raise SystemExit("취소했습니다.")


def build(market, broker, cfg: Config, home: Path, args, title: str = "", paper_start=None):
    """봇 + 로컬 데이터 API + 판단자(Claude, Codex) 연결."""
    from .agent import Council
    from .api import ToolServer
    from .bot import Bot
    from .tools import Tools
    bot = Bot(market, broker, cfg, home, None, title=title, paper_start=paper_start)
    server = ToolServer(Tools(bot), log=lambda m: print(m, flush=True)).start()
    bot.agent = Council(home, cfg.claude, cfg.codex, server, enabled=not args.no_claude, codex=not args.no_codex,
                        ext_cfg=cfg.ext)
    return bot, server


def run_check(client, market, cfg: Config, args) -> None:
    from .net import now_kst
    from .px import money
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
    b = TossBroker(client, market)
    if ok:
        step("국장 시세", lambda: f"삼성전자 {market.last_price('005930'):,.0f}원")
        step("미장 시세", lambda: f"AAPL ${market.last_price('AAPL'):,.2f}")
        step("지수", lambda: f"KOSPI {market.index_change('KOSPI'):+.2%}")
        step("국장 1분봉", lambda: f"최근 {len(market.minutes('005930', 30))}개")
        step("미장 1분봉", lambda: f"최근 {len(market.minutes('AAPL', 30))}개")
        for mk in ("KR", "US"):
            step(f"{'국장' if mk == 'KR' else '미장'} 장 운영 정보", lambda mk=mk: _session_text(market, mk))
        step("환율", lambda: f"1달러 = {market.fx_rate():,.1f}원")
        step("계좌", lambda: f"accountSeq {client.account()}")
        step("원화 주문 가능", lambda: money("KRW", b.cash("KR")))
        step("달러 주문 가능", lambda: money("USD", b.cash("US")) + " (0이면 미장 매수 안 됨 → 토스 앱에서 환전)")
        step("수수료율", lambda: ", ".join(f"{k} {v:.3%}" for k, v in b.fee_rates().items()) or "조회 안 됨 (기본값 사용)")
        step("보유 종목", lambda: ", ".join(f"{v['name']} {v['qty']:g}주" for v in b.positions().values()) or "없음")
        step("서버 조건주문(손절·익절)", lambda: f"진행 중 {len(b.open_conditionals())}건")
    # 판단 모델 연결 (실제로 도구를 한 번 불러보게 함)
    home = Path(tempfile.mkdtemp(prefix="kstock_check_"))
    bot, server = build(market, b, cfg, home, args, title="점검")
    ag = bot.agent
    print(f"  ℹ️ 판단: {ag.status}")
    prompt = ('kstock MCP 도구 get_account 를 딱 한 번 호출해서, 결과의 KR cash 와 US cash 를 '
              '{"ok": true, "krw": 숫자, "usd": 숫자} JSON 으로만 답해. 다른 도구·파일·명령은 쓰지 마.')
    if ag.claude.available:
        print("  … Claude 연결 확인 중 (최대 3분)")
        r = ag.claude.run(prompt, cfg.claude.cycle_model, "low", 180, web=False)
        _report("Claude", r)
    if ag.codex.available:
        print("  … Codex 연결 확인 중 (최대 3분)")
        r = ag.codex.run(prompt, 180)
        _report("Codex", r)
    server.stop()


def _session_text(market, mk: str) -> str:
    from .sessions import SessionClock
    s = SessionClock(market, (mk,)).session(mk)
    return f"다음 정규장 {s.open:%m-%d %H:%M} ~ {s.close:%m-%d %H:%M} (한국시간)" if s else "24시간 안에 장 없음 (휴장)"


def _report(name: str, r) -> None:
    if r.ok and "get_account" in r.tools:
        print(f"  ✅ {name}: 도구 호출 성공 ({r.seconds:.0f}초) → {r.data}")
    elif r.ok:
        print(f"  ⚠️ {name}: 답은 왔지만 도구를 안 씀 ({r.data}) — 도구 연결 확인 필요")
    else:
        hint = " (터미널에서 claude 를 실행해 로그인했는지 확인)" if name == "Claude" else \
            " (터미널에서 codex 를 실행해 ChatGPT 로그인했는지 확인)"
        print(f"  ❌ {name}: {r.error}{hint}")


def main() -> None:
    _utf8_console()
    _load_env_file()
    ap = argparse.ArgumentParser(description="국장·미장 매매 봇 (판단: Claude + Codex)")
    ap.add_argument("command", nargs="?", default="run", choices=["run", "check", "status", "log", "export", "collect", "backfill", "backtest", "us-minutes", "kr-minutes", "all-minutes"])
    ap.add_argument("--test", action="store_true", help="모의투자 (가짜돈, 실제 주문 없음)")
    ap.add_argument("--demo", action="store_true", help="키 없이 가짜 데이터로 시연")
    ap.add_argument("--market", choices=["kr", "us", "all"], default="all", help="돌릴 시장")
    ap.add_argument("--interval", type=int, default=0, help="판단 주기(분), 기본 15")
    ap.add_argument("--no-claude", action="store_true", help="판단 끄기")
    ap.add_argument("--no-codex", action="store_true", help="Codex 끄기 (기본 초단타 신규 진입 보류)")
    ap.add_argument("--adopt", action="store_true", help="원래 갖고 있던 종목도 봇이 관리")
    ap.add_argument("--no-ext", action="store_true", help="미장 프리마켓·국장 애프터마켓 매매 끄기 (정규장만)")
    ap.add_argument("--runner", action="store_true", help="초단타 모드 끄기 → 이익 길게 가져가는 모드 (1/3 익절·3R)")
    ap.add_argument("--reset", action="store_true", help="모의투자 기록 초기화")
    ap.add_argument("--days", type=int, help="분석 또는 수집 일수")
    ap.add_argument("--capital", type=float, default=2000, help="미장 백테스트의 세션별 시작 달러")
    ap.add_argument("--sync", action="store_true", help="미장 백테스트 누락 분봉을 토스에서 조회")
    ap.add_argument("--top", type=int, default=200, help="collect/backfill 대상: 거래대금 상위 몇 종목")
    ap.add_argument("--home", default=str(Path.home() / "kstock_bot_data"))
    from .us_minutes import DEFAULT_SYMBOLS, KR_SYMBOLS
    ap.add_argument("--symbols", help="국장 종목코드 또는 미국 티커 (쉼표 구분)")
    args = ap.parse_args()
    if args.days is None:
        args.days = 14 if args.command in ("export", "backtest") else 365 if args.command in ("us-minutes", "kr-minutes", "all-minutes") else 250
    if args.days < 1:
        ap.error("--days 는 1 이상이어야 합니다")
    if args.command == "backtest" and not 0 < args.capital < float("inf"):
        ap.error("--capital 은 양의 유한한 달러 금액이어야 합니다")
    cfg = Config()
    if args.market != "all":
        cfg.markets = (args.market.upper(),)
    if args.interval:
        cfg.claude.interval_min = max(5, args.interval)
    if not args.runner:
        from .config import apply_scalp
        apply_scalp(cfg)
    if args.interval and cfg.us_cycle_min:
        cfg.us_cycle_min = cfg.claude.interval_min
    if args.no_ext:
        cfg.ext.us_daymarket = cfg.ext.us_premarket = cfg.ext.kr_aftermarket = False

    if args.demo:
        from .demo import run_demo
        run_demo()
        return

    root = Path(args.home)
    home = root / ("test" if args.test else "real")
    home.mkdir(parents=True, exist_ok=True)

    if args.command in ("us-minutes", "kr-minutes", "all-minutes"):
        from .us_minutes import collect
        live = root / "real"
        live.mkdir(exist_ok=True)
        with _run_lock(live):
            if args.command == "all-minutes":
                if args.symbols:
                    ap.error("all-minutes는 전체 종목을 자동 조회합니다")
                from .us_minutes import collect_all
                collect_all(_toss()[1], root, args.days)
                return
            kr = args.command == "kr-minutes"
            symbols = args.symbols if args.symbols is not None else (KR_SYMBOLS if kr else DEFAULT_SYMBOLS)
            collect(_toss()[1], root, symbols, args.days, region="kr" if kr else "us")
        return

    if args.command == "status":
        f = home / "잔고.txt"
        print(f.read_text(encoding="utf-8") if f.exists() else f"아직 기록이 없습니다 ({f})")
        return

    if args.command == "backtest":
        from .us_replay import report
        market = _toss()[1] if args.sync else None
        print(report(home, args.days, args.capital, market))
        return

    if args.command == "export":
        from .journal import export
        out = export(home, args.days, cfg)
        print(f"분석용 묶음을 만들었습니다: {out}\n이 파일을 Claude 에게 주고 '분석해서 고도화해줘' 라고 하면 됩니다.")
        return

    if args.command == "log":
        from .livelog import follow
        print("실시간 로그 보기 (새 내용이 생기면 바로 아래에 나옵니다 · Ctrl+C 로 닫기 · 봇은 계속 돔)")
        try:
            follow(home)
        except KeyboardInterrupt:
            pass
        return

    if args.reset:
        if not args.test:
            raise SystemExit("--reset 은 --test 와 함께만 쓸 수 있습니다 (실거래 기록은 지우지 않음)")
        backup = root / f"test_backup_{datetime.now():%Y%m%d_%H%M%S}"
        shutil.move(str(home), str(backup))
        home.mkdir(parents=True)
        print(f"모의투자 기록을 {backup} 로 옮기고 처음부터 새로 시작합니다.")

    client, market = _toss()

    if args.command == "check":
        return run_check(client, market, cfg, args)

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

    with _run_lock(home):
        _run_bot(client, market, cfg, home, args)


def _run_bot(client, market, cfg, home, args):
    if args.test:
        from .broker import PaperBroker
        usd = 0.0
        if not (home / "paper_cash.json").exists():
            try:
                usd = round(cfg.paper.usd_in_krw / market.fx_rate(), 2)
            except Exception as e:
                usd = round(cfg.paper.usd_in_krw / 1400, 2)
                print(f"(환율 조회 실패 → 1달러=1,400원으로 계산: {e})")
        broker = PaperBroker(market, home, cfg.paper.krw, usd)
        title, start = "모의투자 (가짜돈)", broker.start
    else:
        from .toss import TossBroker
        broker = TossBroker(client, market, order_file=home / "pending_orders.json")
        _confirm_real(cfg, broker)
        title, start = "실거래", None
    bot, server = build(market, broker, cfg, home, args, title=title, paper_start=start)
    try:
        bot.run_forever(adopt=args.adopt)
    except KeyboardInterrupt:
        print("\n종료합니다. 다음에 켜면 계좌를 확인하고 이어서 진행합니다 (서버에 걸린 손절·익절은 그대로 유지).")
    finally:
        server.stop()


if __name__ == "__main__":
    main()
