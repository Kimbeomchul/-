from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from kstock_bot import us_replay as replay
from kstock_bot.config import Config, apply_scalp
from kstock_bot.models import Candle
from kstock_bot.sessions import Session


def test_report_uses_prior_observations_and_replays_offline(tmp_path):
    start = datetime(2026, 12, 3, 23, 30)
    end = start + timedelta(hours=4)
    session = Session("US", "2026-12-03", start, end)
    replay.record_candidates(tmp_path, session, start + timedelta(minutes=22, seconds=59), ["AAA", "BBB"])
    bars = []
    for i in range(60):
        t = start + timedelta(minutes=i)
        if i == 22:
            c = Candle(t, 10, 10.10, 10, 10.10, 6_000_000)
        elif i == 23:
            c = Candle(t, 10.10, 11, 10, 10.8, 1_000_000)
        else:
            c = Candle(t, 10, 10, 10, 10, 1_000_000)
        bars.append(c)
    market = SimpleNamespace(session_minutes=lambda *args: bars)
    empty = replay.report(tmp_path, market=market, now=start + timedelta(minutes=30))
    assert "마감 0세션" in empty
    now = end + timedelta(minutes=5)
    first = replay.report(tmp_path, market=market, now=now)
    assert first == replay.report(tmp_path, now=now)
    assert "1종목  1건 · 승률 100.0%" in first
    assert "2종목 · 같은 총위험  2건 · 승률 100.0%" in first
    assert "분봉 미수집 0" in first
    cfg = apply_scalp(Config())
    series = {"AAA": {b.ts: b for b in bars}}
    late = [(start + timedelta(minutes=23), ["AAA"])]
    assert start + timedelta(minutes=23) not in replay.signals(start, end, late, series, cfg)


def test_statistics_groups_simultaneous_exits_and_uses_net_pnl():
    t = datetime(2026, 12, 4)
    stats = replay.statistics([(t, 6), (t, -4), (t + timedelta(minutes=1), -2)])
    for part in ["3건", "승률 33.3%", "손익비 2.00", "PF 1.00", "실현 최대낙폭 $2.00"]:
        assert part in stats
    assert replay.statistics([]).startswith("0건")
    assert "PF —" in replay.statistics([(t, 2)])


@pytest.mark.parametrize("low,high,expected", [(9.5, 11, -1), (10, 11, 1)])
def test_same_bar_stop_first_and_costs(low, high, expected):
    cfg = apply_scalp(Config())
    t = datetime(2026, 12, 3, 23, 55)
    bar = Candle(t, 10, high, low, 10, 10000)
    day = (t, t + replay.MINUTE, [], {"AAA": {t: bar}}, 0)
    trades, unresolved = replay.simulate(day, {t: [("AAA", 10)]}, 2000, replay.BASELINE, cfg)
    assert unresolved == 0 and len(trades) == 1 and trades[0][1] * expected > 0


def test_longer_intraday_replay_and_close_deadline():
    cfg = apply_scalp(Config())
    start = datetime(2026, 12, 4, 23, 50)
    end = start + 50 * replay.MINUTE
    bars = {}
    for i in range(50):
        t = start + i * replay.MINUTE
        bars[t] = Candle(t, 10, 11 if i == 20 else 10, 10, 10, 10000)
    day = (start, end, [], {"AAA": bars}, 0)
    entries = {start: [("AAA", 10)]}
    current = replay.allocations(cfg)[-1]
    def result(allocation):
        trades, unresolved = replay.simulate(day, entries, 2000, allocation, cfg)
        assert not unresolved and len(trades) == 1
        return trades[0]
    assert result(replay.BASELINE)[0] == start + 15 * replay.MINUTE
    assert result(current)[0] == start + 20 * replay.MINUTE
    bars[start + 20 * replay.MINUTE].high = 10
    assert result(current)[0] == end - cfg.us_filter.exit_before_close_min * replay.MINUTE
