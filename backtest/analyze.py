"""백테스트 실행 + 결과 표 생성 → backtest/report.md"""
import sys
from collections import Counter, defaultdict
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from backtest.simulate import (BUY_COST, END, SELL_COST, START, load, load_news, run,  # noqa: E402
                               summarize)

OUT = Path(__file__).parent / "report.md"
CAP = 3_000_000


def won(x):
    return f"{x:+,.0f}원"


def pct(x):
    return f"{x:+.1%}"


def ambiguous(d, t) -> bool:
    """진입일에 손절가·1차익절가가 둘 다 범위 안 → 일봉으로는 순서를 알 수 없는 거래."""
    b = d.bars[t.code].iloc[d.pos[t.code][t.entry_date]]
    return b.high >= t.tp1 and b.low <= t.stop


def group_stats(trades, key):
    g = defaultdict(list)
    for t in trades:
        g[key(t)].append(t)
    rows = []
    for k, ts in g.items():
        wins = sum(t.pnl > 0 for t in ts)
        rows.append((k, len(ts), wins / len(ts), sum(t.r_multiple for t in ts) / len(ts), sum(t.pnl for t in ts)))
    return sorted(rows, key=lambda r: -r[1])


def main():
    d = load()
    load_news(d, d.universe.code)
    lines = [f"# 백테스트 결과 ({START.date()} ~ {END.date()}, 자금 300만원)\n"]

    # ---- 벤치마크
    k = d.index["KOSPI"]; q = d.index["KOSDAQ"]
    before = k.index[k.index < START][-1]
    bm_k = k.loc[END, "close"] / k.loc[before, "close"] - 1
    bm_q = q.loc[END, "close"] / q.loc[before, "close"] - 1
    ew = []
    for code, df in d.bars.items():
        s = df.set_index("date").close
        if before in s.index and END in s.index:
            ew.append(s[END] / s[before] - 1)
    lines.append(f"**같은 기간 시장**: KOSPI {pct(bm_k)}, KOSDAQ {pct(bm_q)}, "
                 f"대상 {len(ew)}종목 단순보유 평균 {pct(sum(ew) / len(ew))}\n")

    # ---- 변형별 요약
    variants = {"A": "기본 엔진", "B": "+ 외인·기관 3일 순매수", "C": "+ 수급 + 악재뉴스 제외"}
    res = {}
    lines.append("## 1. 전략별 요약\n")
    lines.append("| 전략 | 장중 가정 | 거래수 | 승률 | 손익비(PF) | 평균R | 1년 수익률 | 최대낙폭 | 스윙전환 |")
    lines.append("|---|---|---|---|---|---|---|---|---|")
    for v, label in variants.items():
        for cons in (False, True):
            r = run(d, v, cons)
            res[(v, cons)] = r
            s = summarize(r, CAP)
            lines.append(f"| {v}. {label} | {'비관' if cons else '낙관'} | {s['거래수']} | {s['승률']:.0%} | "
                         f"{s['손익비(PF)']:.2f} | {s['평균R']:+.2f} | **{pct(s['수익률'])}** | {s['MDD']:.1%} | {s['스윙전환']} |")
    lines.append("\n- 낙관: 양봉이면 시가→저가→고가→종가 순서로 움직였다고 가정 (익절이 먼저 닿는 경우가 많아짐)")
    lines.append("- 비관: 진입한 날 손절가와 익절가가 둘 다 닿았으면 무조건 손절이 먼저라고 가정")
    lines.append("- 실제 결과는 이 둘 사이 어딘가 (분봉 1년치가 없어서 더 좁힐 수 없음)\n")

    # ---- 애매한 거래 / 확실한 거래
    base = res[("A", False)]["trades"]
    amb = [t for t in base if ambiguous(d, t)]
    clean = [t for t in base if not ambiguous(d, t)]
    lines.append("## 2. 결과가 가정에 따라 갈리는 이유\n")
    lines.append(f"- 기본 엔진 거래 {len(base)}건 중 **{len(amb)}건({len(amb) / len(base):.0%})**은 진입한 날 "
                 f"손절가와 익절가가 모두 닿음 → 일봉으로는 승패를 알 수 없음")
    cw = sum(t.pnl > 0 for t in clean)
    lines.append(f"- 순서와 상관없이 결과가 확실한 {len(clean)}건: 승률 {cw / len(clean):.0%}, "
                 f"평균 {sum(t.r_multiple for t in clean) / len(clean):+.2f}R, 합계 {won(sum(t.pnl for t in clean))}\n")

    # ---- 비용
    turnover = sum(t.entry * t.qty for t in base)
    cost = sum(t.entry * t.qty * BUY_COST + sum(p * q * SELL_COST for _, p, q, _ in t.exits) for t in base)
    lines.append("## 3. 거래 비용\n")
    lines.append(f"- 1년 매수 총액 {turnover / 1e8:.1f}억원 (자금의 {turnover / CAP:.0f}배 회전)")
    lines.append(f"- 수수료+거래세+슬리피지 합계 약 **{cost:,.0f}원** = 초기자금의 {cost / CAP:.0%}")
    lines.append(f"- 거래 1건당 평균 {cost / len(base):,.0f}원 → 하루 1~2번만 매매해도 비용이 수익을 크게 깎음\n")

    # ---- 수급
    lines.append("## 4. 외인·기관 수급 효과 (기본 엔진 거래를 수급으로 나눠 봄)\n")
    for cons in (False, True):
        tr = res[("A", cons)]["trades"]
        lines.append(f"**{'비관' if cons else '낙관'} 가정**\n")
        lines.append("| 진입 전 3일 외인+기관 | 거래수 | 승률 | 평균R | 손익 합계 |")
        lines.append("|---|---|---|---|---|")

        def fk(t):
            if t.flow3 is None:
                return "데이터 없음"
            return "순매수" if t.flow3 > 0 else "순매도"
        for kname, n, wr, ar, tot in group_stats(tr, fk):
            lines.append(f"| {kname} | {n} | {wr:.0%} | {ar:+.2f} | {won(tot)} |")
        lines.append("")

    # ---- 뉴스
    lines.append("## 5. 뉴스(호재/악재) 효과\n")
    covered = [t for t in base if t.news != "미확인"]
    lines.append(f"- 뉴스 데이터가 진입일까지 남아 있는 거래: {len(covered)}/{len(base)}건 "
                 f"(네이버가 종목당 최근 2,000건만 제공 → 뉴스 많은 대형주는 과거분 없음)\n")
    for cons in (False, True):
        tr = res[("A", cons)]["trades"]
        lines.append(f"**{'비관' if cons else '낙관'} 가정**\n")
        lines.append("| 전일 09시~당일 09시 뉴스 | 거래수 | 승률 | 평균R | 손익 합계 |")
        lines.append("|---|---|---|---|---|")
        for kname, n, wr, ar, tot in group_stats(tr, lambda t: t.news):
            lines.append(f"| {kname} | {n} | {wr:.0%} | {ar:+.2f} | {won(tot)} |")
        lines.append("")

    # ---- 청산 사유
    lines.append("## 6. 청산 사유 (기본 엔진, 낙관/비관)\n")
    c1 = Counter(e[3] for t in res[("A", False)]["trades"] for e in t.exits)
    c2 = Counter(e[3] for t in res[("A", True)]["trades"] for e in t.exits)
    lines.append("| 사유 | 낙관 | 비관 |")
    lines.append("|---|---|---|")
    for kname in sorted(set(c1) | set(c2), key=lambda x: -(c1[x] + c2[x])):
        lines.append(f"| {kname} | {c1[kname]} | {c2[kname]} |")
    lines.append("")

    # ---- 스윙
    sw = [t for t in base if t.swing]
    lines.append("## 7. 스윙 전환\n")
    if sw:
        alt = 0.0
        for t in sw:
            b = d.bars[t.code].iloc[d.pos[t.code][t.entry_date]]
            same_day = [(p, q) for dt, p, q, _ in t.exits if dt == t.entry_date]
            rest = t.qty - sum(q for _, q in same_day)
            out = sum(p * q * (1 - SELL_COST) for p, q in same_day) + b.close * rest * (1 - SELL_COST)
            alt += out - t.entry * t.qty * (1 + BUY_COST)
        lines.append(f"- 스윙 전환 {len(sw)}건, 승률 {sum(t.pnl > 0 for t in sw) / len(sw):.0%}, "
                     f"손익 합계 {won(sum(t.pnl for t in sw))} (당일 정리했다면 {won(alt)})")
        lines.append("- 조건(지수 -0.7% 이하인데 종목은 고가권·5/20일선 위)이 까다로워서 1년에 몇 번 안 나옴\n")

    # ---- 월별
    lines.append("## 8. 월별 손익 (기본 엔진)\n")
    lines.append("| 월 | 낙관 | 비관 |")
    lines.append("|---|---|---|")
    m1 = defaultdict(float); m2 = defaultdict(float)
    for t in res[("A", False)]["trades"]:
        m1[t.exit_date.strftime("%Y-%m")] += t.pnl
    for t in res[("A", True)]["trades"]:
        m2[t.exit_date.strftime("%Y-%m")] += t.pnl
    for m in sorted(set(m1) | set(m2)):
        lines.append(f"| {m} | {won(m1[m])} | {won(m2[m])} |")
    lines.append("")

    # ---- 설정 바꿔보기
    from kstock_bot.config import Config

    def cfgw(**kw):
        c = Config()
        for k, v in kw.items():
            sect, attr = k.split("__")
            setattr(getattr(c, sect), attr, v)
        return c
    old = {"risk__max_positions": 3, "risk__tp1_pct": 0.0}
    tests = {"현재 기본값 (1종목, 1차익절 +1.5%, 이후 본전손절)": {},
             "이전 설정 (3종목, 1차익절 손절폭×1.5)": old,
             "1종목, 1차익절 손절폭×1.5": {"risk__tp1_pct": 0.0},
             "1종목, 1차익절 +1.0%": {"risk__tp1_pct": 0.010},
             "1종목, 1차익절 +1.5%, 원래 손절 유지": {"risk__after_tp1_stop": "keep"}}
    lines.append("## 9. 설정을 바꾸면? (같은 데이터로 돌린 것이라 과최적화 주의)\n")
    lines.append("| 설정 | 거래수 | 낙관 수익률 | 비관 수익률 | 비관 최대낙폭 |")
    lines.append("|---|---|---|---|---|")
    for name, kw in tests.items():
        so = summarize(run(d, "A", False, cfgw(**kw)), CAP)
        sc = summarize(run(d, "A", True, cfgw(**kw)), CAP)
        lines.append(f"| {name} | {so['거래수']} | {pct(so['수익률'])} | {pct(sc['수익률'])} | {sc['MDD']:.0%} |")
    lines.append("")

    OUT.write_text("\n".join(lines), encoding="utf-8")
    print("\n".join(lines))


if __name__ == "__main__":
    main()
