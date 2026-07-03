"""Tests for the fundamental & news filter.

Covers: asset mapping, lexicon sentiment (incl. negation), event calendar
loading + blackout windows, file news provider, filter decisions (blackout
veto, sentiment veto, soft component), the no-lookahead invariant, config
parsing, scanner integration, backtest integration, and ledger rows.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pandas as pd
import pytest

from breakq.shared.config import EngineConfig, FundamentalsConfig
from breakq.infrastructure.config_loader import load_config
from breakq.infrastructure.data import SyntheticProvider
from breakq.application.backtest import Backtester
from breakq.application.scanning import Scanner
from breakq.infrastructure.fundamentals import (
    CalendarEvent,
    EventCalendar,
    FileNewsProvider,
    FundamentalFilter,
    NewsItem,
    NullNewsProvider,
    aggregate_sentiment,
    aliases,
    base_asset,
    score_text,
)
from breakq.infrastructure.ledger import LedgerWriter, load_raw
from breakq.domain.signals import DonchianBreakout

from conftest import make_breakout_df

UTC = timezone.utc
NOW = datetime(2026, 6, 10, 12, 0, tzinfo=UTC)


def _enabled_cfg(**overrides) -> FundamentalsConfig:
    base = dict(enabled=True, news_provider="none", sentiment_veto=0.5,
                sentiment_lookback_hours=24.0, sentiment_half_life_hours=6.0,
                blackout_pre_hours=12.0, blackout_post_hours=2.0,
                min_impact="high")
    base.update(overrides)
    return FundamentalsConfig(**base)


def _item(hours_ago: float, title: str, body: str = "", tags=(), now=NOW) -> NewsItem:
    return NewsItem(ts=now - timedelta(hours=hours_ago), title=title,
                    body=body, tags=tuple(tags))


# -----------------------------------------------------------------
# Asset mapping
# -----------------------------------------------------------------

class TestAssets:
    @pytest.mark.parametrize("symbol,expected", [
        ("BTCUSDT", "BTC"),
        ("ETHUSDC", "ETH"),
        ("SOLBUSD", "SOL"),
        ("BTC-USD", "BTC"),
        ("ETH/USDT", "ETH"),
        ("btcusdt", "BTC"),
        ("AAPL", "AAPL"),
        ("DOGEFDUSD", "DOGE"),
        ("ETHBTC", "ETH"),
    ])
    def test_base_asset(self, symbol, expected):
        assert base_asset(symbol) == expected

    def test_quote_only_symbol_is_not_emptied(self):
        # "USDT" alone must not strip itself to nothing
        assert base_asset("USDT") == "USDT"

    def test_aliases_include_code_and_names(self):
        assert "BTC" in aliases("BTC")
        assert "Bitcoin" in aliases("BTC")

    def test_aliases_unknown_asset_falls_back_to_code(self):
        assert aliases("ZZZ") == ("ZZZ",)


# -----------------------------------------------------------------
# Sentiment lexicon
# -----------------------------------------------------------------

class TestScoreText:
    def test_negative_terms(self):
        assert score_text("Major exchange hacked, $400M in Bitcoin stolen") < -0.5

    def test_positive_terms(self):
        assert score_text("Bitcoin surges to record high on ETF approval") > 0.5

    def test_neutral_text(self):
        assert score_text("Bitcoin price unchanged in quiet weekend trading") == 0.0

    def test_negation_flips_negative_term(self):
        plain = score_text("exchange hacked")
        negated = score_text("exchange denies hacked rumors")
        assert plain < 0
        assert negated > 0  # flipped to (dampened) positive

    def test_clipped_to_unit_interval(self):
        text = "hack hack hack crash crash bankruptcy fraud scam lawsuit"
        assert score_text(text) == -1.0
        assert score_text("surge surge soar rally approval adoption gains") == 1.0

    def test_phrases_not_double_counted(self):
        # "etf approval" must consume the word "approval"
        phrase_only = score_text("etf approval")
        assert phrase_only == pytest.approx(2.5 / 3.0)

    def test_empty(self):
        assert score_text("") == 0.0


class TestAggregateSentiment:
    def test_no_items_returns_none(self):
        assert aggregate_sentiment([], aliases("BTC"), NOW) is None

    def test_irrelevant_items_returns_none(self):
        items = [_item(1.0, "Dogecoin crashes after celebrity tweet")]
        assert aggregate_sentiment(items, aliases("BTC"), NOW) is None

    def test_relevance_by_alias_name(self):
        items = [_item(1.0, "Bitcoin surges past resistance on strong inflows")]
        res = aggregate_sentiment(items, aliases("BTC"), NOW)
        assert res is not None and res.score > 0 and res.n_items == 1

    def test_relevance_by_tag(self):
        items = [_item(1.0, "Network outage halts withdrawals", tags=["BTC"])]
        res = aggregate_sentiment(items, aliases("BTC"), NOW)
        assert res is not None and res.score < 0

    def test_word_boundary_no_substring_match(self):
        # "DOT" must not match inside "anecdote"
        items = [_item(1.0, "An anecdote about market crashes")]
        assert aggregate_sentiment(items, aliases("DOT"), NOW) is None

    def test_future_items_ignored_no_lookahead(self):
        future = NewsItem(ts=NOW + timedelta(hours=1),
                          title="Bitcoin crashes 20% after exchange hack")
        past = _item(2.0, "Bitcoin rallies on ETF inflows")
        with_future = aggregate_sentiment([past, future], aliases("BTC"), NOW)
        without = aggregate_sentiment([past], aliases("BTC"), NOW)
        assert with_future == without
        assert with_future.score > 0

    def test_items_outside_lookback_ignored(self):
        stale = _item(48.0, "Bitcoin hacked, billions stolen")
        assert aggregate_sentiment([stale], aliases("BTC"), NOW,
                                   lookback_hours=24.0) is None

    def test_recency_weighting_favors_fresh_news(self):
        fresh_bad = _item(0.5, "Bitcoin exchange hacked, funds stolen")
        old_good = _item(20.0, "Bitcoin rallies on adoption milestone")
        res = aggregate_sentiment([fresh_bad, old_good], aliases("BTC"), NOW)
        assert res.score < 0  # 0.5h-old hack dominates 20h-old rally
        assert res.n_items == 2


# -----------------------------------------------------------------
# Event calendar
# -----------------------------------------------------------------

class TestEventCalendar:
    def _calendar(self):
        return EventCalendar([
            CalendarEvent(ts=datetime(2026, 6, 17, 18, 0, tzinfo=UTC),
                          name="FOMC", impact="high", scope="global"),
            CalendarEvent(ts=datetime(2026, 6, 20, 0, 0, tzinfo=UTC),
                          name="ARB unlock", impact="medium", scope="ARB"),
        ])

    def test_blackout_inside_pre_window(self):
        cal = self._calendar()
        ts = datetime(2026, 6, 17, 8, 0, tzinfo=UTC)  # 10h before FOMC
        ev = cal.active_blackout("BTCUSDT", "BTC", ts, 12.0, 2.0)
        assert ev is not None and ev.name == "FOMC"

    def test_blackout_inside_post_window(self):
        cal = self._calendar()
        ts = datetime(2026, 6, 17, 19, 30, tzinfo=UTC)  # 1.5h after FOMC
        assert cal.active_blackout("BTCUSDT", "BTC", ts, 12.0, 2.0) is not None

    def test_no_blackout_outside_window(self):
        cal = self._calendar()
        before = datetime(2026, 6, 17, 5, 0, tzinfo=UTC)   # 13h before
        after = datetime(2026, 6, 17, 21, 0, tzinfo=UTC)   # 3h after
        assert cal.active_blackout("BTCUSDT", "BTC", before, 12.0, 2.0) is None
        assert cal.active_blackout("BTCUSDT", "BTC", after, 12.0, 2.0) is None

    def test_scope_filters_symbols(self):
        cal = self._calendar()
        ts = datetime(2026, 6, 19, 20, 0, tzinfo=UTC)  # 4h before ARB unlock
        assert cal.active_blackout("ARBUSDT", "ARB", ts, 12.0, 2.0,
                                   min_impact="medium") is not None
        assert cal.active_blackout("BTCUSDT", "BTC", ts, 12.0, 2.0,
                                   min_impact="medium") is None

    def test_min_impact_threshold(self):
        cal = self._calendar()
        ts = datetime(2026, 6, 19, 20, 0, tzinfo=UTC)
        # medium event ignored when only high impact matters
        assert cal.active_blackout("ARBUSDT", "ARB", ts, 12.0, 2.0,
                                   min_impact="high") is None

    def test_invalid_impact_raises(self):
        with pytest.raises(ValueError, match="invalid impact"):
            CalendarEvent(ts=NOW, name="X", impact="extreme")

    def test_next_event(self):
        cal = self._calendar()
        ts = datetime(2026, 6, 1, 0, 0, tzinfo=UTC)
        nxt = cal.next_event("BTCUSDT", "BTC", ts)
        assert nxt is not None and nxt.name == "FOMC"

    def test_from_yaml(self, tmp_path):
        path = tmp_path / "cal.yaml"
        path.write_text(
            "events:\n"
            "  - ts: 2026-06-17T18:00:00Z\n"
            "    name: FOMC\n"
            "    impact: high\n"
            "    scope: global\n"
            "  - ts: 2026-06-20T00:00:00Z\n"
            "    name: ARB unlock\n"
            "    impact: medium\n"
            "    scope: ARB\n",
            encoding="utf-8",
        )
        cal = EventCalendar.from_yaml(str(path))
        assert len(cal) == 2
        assert cal.events[0].name == "FOMC"
        assert cal.events[0].ts == datetime(2026, 6, 17, 18, 0, tzinfo=UTC)

    def test_from_yaml_rejects_event_without_name(self, tmp_path):
        path = tmp_path / "bad.yaml"
        path.write_text("events:\n  - ts: 2026-06-17T18:00:00Z\n", encoding="utf-8")
        with pytest.raises(ValueError, match="needs 'ts' and 'name'"):
            EventCalendar.from_yaml(str(path))

    def test_empty_yaml(self, tmp_path):
        path = tmp_path / "empty.yaml"
        path.write_text("", encoding="utf-8")
        assert len(EventCalendar.from_yaml(str(path))) == 0


# -----------------------------------------------------------------
# File news provider
# -----------------------------------------------------------------

def _write_news_file(path, records):
    with open(path, "w", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec) + "\n")


class TestFileNewsProvider:
    def test_load_and_time_bound(self, tmp_path):
        path = str(tmp_path / "news.jsonl")
        _write_news_file(path, [
            {"ts": "2026-06-10T08:00:00Z", "title": "early", "tags": ["BTC"]},
            {"ts": "2026-06-10T16:00:00Z", "title": "late", "tags": ["BTC"]},
        ])
        provider = FileNewsProvider(path)
        seen = provider.fetch("BTC", NOW)  # NOW = 12:00
        assert [it.title for it in seen] == ["early"]

    def test_malformed_lines_skipped(self, tmp_path):
        path = str(tmp_path / "news.jsonl")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("not json\n")
            fh.write(json.dumps({"ts": "2026-06-10T08:00:00Z", "title": "ok"}) + "\n")
            fh.write(json.dumps({"title": "missing ts"}) + "\n")
        provider = FileNewsProvider(path)
        assert len(provider.items) == 1
        assert provider.items[0].title == "ok"


# -----------------------------------------------------------------
# FundamentalFilter decisions
# -----------------------------------------------------------------

class _StubNews:
    def __init__(self, items):
        self.items = items

    def fetch(self, asset, now):  # noqa: ARG002
        return self.items


class TestFundamentalFilter:
    def test_disabled_always_allows(self):
        flt = FundamentalFilter.disabled()
        d = flt.evaluate("BTCUSDT", "long", NOW)
        assert d.allowed and d.reason is None and d.component is None

    def test_blackout_vetoes_both_directions(self):
        cal = EventCalendar([CalendarEvent(
            ts=NOW + timedelta(hours=6), name="FOMC", impact="high")])
        flt = FundamentalFilter(_enabled_cfg(), news=NullNewsProvider(), calendar=cal)
        for direction in ("long", "short"):
            d = flt.evaluate("BTCUSDT", direction, NOW)
            assert not d.allowed
            assert d.reason == "news_blackout:FOMC"
            assert d.blackout_event == "FOMC"
            assert d.hours_to_event == pytest.approx(6.0)

    def test_negative_sentiment_vetoes_long_allows_short(self):
        news = _StubNews([_item(1.0, "Bitcoin exchange hacked, funds stolen in breach")])
        flt = FundamentalFilter(_enabled_cfg(), news=news, calendar=EventCalendar([]))
        d_long = flt.evaluate("BTCUSDT", "long", NOW)
        assert not d_long.allowed and d_long.reason == "sentiment_conflict"
        d_short = flt.evaluate("BTCUSDT", "short", NOW)
        assert d_short.allowed
        assert d_short.component > 0.5  # negative news aligns with a short

    def test_positive_sentiment_vetoes_short_allows_long(self):
        news = _StubNews([_item(1.0, "Bitcoin surges to record high on ETF approval")])
        flt = FundamentalFilter(_enabled_cfg(), news=news, calendar=EventCalendar([]))
        assert not flt.evaluate("BTCUSDT", "short", NOW).allowed
        d_long = flt.evaluate("BTCUSDT", "long", NOW)
        assert d_long.allowed and d_long.component > 0.5

    def test_mild_sentiment_allows_with_component(self):
        news = _StubNews([_item(1.0, "Bitcoin gains in quiet weekend trading")])
        flt = FundamentalFilter(_enabled_cfg(), news=news, calendar=EventCalendar([]))
        d = flt.evaluate("BTCUSDT", "long", NOW)
        assert d.allowed
        assert d.sentiment is not None and 0 < d.sentiment < 0.5
        assert d.component == pytest.approx(0.5 + 0.5 * d.sentiment)

    def test_no_news_is_neutral(self):
        flt = FundamentalFilter(_enabled_cfg(), news=NullNewsProvider(),
                                calendar=EventCalendar([]))
        d = flt.evaluate("BTCUSDT", "long", NOW)
        assert d.allowed and d.sentiment is None and d.component is None
        assert d.news_count == 0

    def test_sentiment_veto_zero_disables_veto(self):
        news = _StubNews([_item(1.0, "Bitcoin exchange hacked, funds stolen in breach")])
        flt = FundamentalFilter(_enabled_cfg(sentiment_veto=0.0), news=news,
                                calendar=EventCalendar([]))
        d = flt.evaluate("BTCUSDT", "long", NOW)
        assert d.allowed
        assert d.component < 0.5  # still penalized via the soft component

    def test_no_lookahead_future_news_does_not_change_decision(self):
        past = _item(2.0, "Bitcoin rallies on ETF inflows")
        future = NewsItem(ts=NOW + timedelta(hours=3),
                          title="Bitcoin crashes after massive exchange hack")
        flt_with = FundamentalFilter(_enabled_cfg(), news=_StubNews([past, future]),
                                     calendar=EventCalendar([]))
        flt_without = FundamentalFilter(_enabled_cfg(), news=_StubNews([past]),
                                        calendar=EventCalendar([]))
        assert flt_with.evaluate("BTCUSDT", "long", NOW) == \
               flt_without.evaluate("BTCUSDT", "long", NOW)

    def test_accepts_pandas_timestamp(self):
        flt = FundamentalFilter(_enabled_cfg(), news=NullNewsProvider(),
                                calendar=EventCalendar([]))
        d = flt.evaluate("BTCUSDT", "long", pd.Timestamp("2026-06-10T12:00:00Z"))
        assert d.allowed

    def test_snapshot_round_values(self):
        news = _StubNews([_item(1.0, "Bitcoin surges to record high on ETF approval")])
        cal = EventCalendar([CalendarEvent(ts=NOW + timedelta(hours=3),
                                           name="CPI", impact="high")])
        flt = FundamentalFilter(_enabled_cfg(), news=news, calendar=cal)
        snap = flt.evaluate("BTCUSDT", "long", NOW).to_snapshot()
        assert snap["blackout_event"] == "CPI"
        assert snap["hours_to_event"] == pytest.approx(3.0)
        assert snap["news_count"] == 1
        assert -1.0 <= snap["sentiment"] <= 1.0
        assert 0.0 <= snap["component"] <= 1.0

    def test_unknown_provider_raises(self):
        with pytest.raises(ValueError, match="unknown fundamentals.news_provider"):
            FundamentalFilter(_enabled_cfg(news_provider="bloomberg"))

    def test_file_provider_requires_path(self):
        with pytest.raises(ValueError, match="requires fundamentals.news_file"):
            FundamentalFilter(_enabled_cfg(news_provider="file"))


# -----------------------------------------------------------------
# Config parsing
# -----------------------------------------------------------------

class TestConfig:
    def test_defaults_disabled(self):
        cfg = EngineConfig()
        assert cfg.fundamentals.enabled is False
        assert cfg.score_weights.get("news") == 0.0

    def test_yaml_overrides(self, tmp_path):
        path = tmp_path / "cfg.yaml"
        path.write_text(
            "fundamentals:\n"
            "  enabled: true\n"
            "  news_provider: file\n"
            "  news_file: news.jsonl\n"
            "  sentiment_veto: 0.7\n"
            "  blackout_pre_hours: 24\n"
            "score_weights:\n"
            "  news: 0.1\n",
            encoding="utf-8",
        )
        cfg = load_config(str(path))
        assert cfg.fundamentals.enabled is True
        assert cfg.fundamentals.news_provider == "file"
        assert cfg.fundamentals.sentiment_veto == 0.7
        assert cfg.fundamentals.blackout_pre_hours == 24
        assert cfg.score_weights["news"] == 0.1
        # untouched defaults survive
        assert cfg.fundamentals.blackout_post_hours == 2.0


# -----------------------------------------------------------------
# Scanner integration
# -----------------------------------------------------------------

class _FrameProvider:
    """Serves a fixed pre-built frame for every symbol (closed bars)."""

    calendar = "24/7"

    def __init__(self, df):
        self.df = df

    def fetch_ohlcv(self, symbol, timeframe, limit):  # noqa: ARG002
        return self.df


def _fresh_breakout_df():
    """Engineered breakout dataframe re-indexed so its LAST row is the newest
    CLOSED 1h bar (open one hour before the current boundary): fresh enough for
    the staleness check, and genuinely closed so the candle-hygiene gate keeps
    it (a bar opening at the current hour is still forming)."""
    df = make_breakout_df(n=300)
    end = pd.Timestamp.now(tz="UTC").floor("1h") - pd.Timedelta(hours=1)
    df.index = pd.date_range(end=end, periods=len(df), freq="1h")
    return df


def _breakout_strategy():
    # same neutralized gates as test_signals.py: isolate the engineered bar
    return DonchianBreakout({"adx_min": 0, "vol_z_min": 2.0})


def _scan_cfg() -> EngineConfig:
    cfg = EngineConfig()
    cfg.scan.provider = "synthetic"
    cfg.scan.symbols = ["TESTUSDT"]
    cfg.scan.timeframe = "1h"
    cfg.risk.min_score = 0.0
    cfg.ledger.include_vetoed = True
    return cfg


class TestScannerIntegration:
    def test_breakout_fires_without_filter(self):
        cfg = _scan_cfg()
        scanner = Scanner(_FrameProvider(_fresh_breakout_df()), [_breakout_strategy()], cfg)
        sigs = scanner.scan_once()
        assert len(sigs) == 1
        assert sigs[0].direction == "long"
        assert "news" not in sigs[0].components

    def test_catastrophic_news_vetoes_long(self, tmp_path):
        df = _fresh_breakout_df()
        cfg = _scan_cfg()
        signal_ts = df.index[-1]
        news = _StubNews([NewsItem(
            ts=signal_ts - pd.Timedelta(hours=1),
            title="TEST exchange hacked, all funds stolen in massive breach",
        )])
        flt = FundamentalFilter(_enabled_cfg(), news=news, calendar=EventCalendar([]))
        ledger_path = str(tmp_path / "scan.jsonl")
        ledger = LedgerWriter(ledger_path, buffer_size=1)
        scanner = Scanner(_FrameProvider(df), [_breakout_strategy()], cfg,
                          ledger=ledger, fundamentals=flt)
        sigs = scanner.scan_once()
        ledger.close()
        assert sigs == []
        rows = load_raw(ledger_path)
        vetoed = [r for r in rows if r["lifecycle"]["state"] == "VETOED"]
        assert len(vetoed) == 1
        assert vetoed[0]["lifecycle"]["veto_reason"] == "sentiment_conflict"
        fund = vetoed[0]["features"]["fundamentals"]
        assert fund["sentiment"] < -0.5
        assert fund["news_count"] == 1

    def test_blackout_vetoes_signal(self, tmp_path):
        df = _fresh_breakout_df()
        cfg = _scan_cfg()
        cal = EventCalendar([CalendarEvent(
            ts=(df.index[-1] + pd.Timedelta(hours=4)).to_pydatetime(),
            name="FOMC", impact="high")])
        flt = FundamentalFilter(_enabled_cfg(), news=NullNewsProvider(), calendar=cal)
        ledger_path = str(tmp_path / "scan.jsonl")
        ledger = LedgerWriter(ledger_path, buffer_size=1)
        scanner = Scanner(_FrameProvider(df), [_breakout_strategy()], cfg,
                          ledger=ledger, fundamentals=flt)
        assert scanner.scan_once() == []
        ledger.close()
        rows = load_raw(ledger_path)
        assert rows[0]["lifecycle"]["veto_reason"] == "news_blackout:FOMC"
        assert rows[0]["features"]["fundamentals"]["blackout_event"] == "FOMC"

    def test_positive_news_passes_and_scores_component(self, tmp_path):
        df = _fresh_breakout_df()
        cfg = _scan_cfg()
        cfg.score_weights["news"] = 0.1
        news = _StubNews([NewsItem(
            ts=df.index[-1] - pd.Timedelta(hours=1),
            title="TEST surges to record high on ETF approval and adoption",
        )])
        flt = FundamentalFilter(_enabled_cfg(), news=news, calendar=EventCalendar([]))
        ledger_path = str(tmp_path / "scan.jsonl")
        ledger = LedgerWriter(ledger_path, buffer_size=1)
        scanner = Scanner(_FrameProvider(df), [_breakout_strategy()], cfg,
                          ledger=ledger, fundamentals=flt)
        sigs = scanner.scan_once()
        ledger.close()
        assert len(sigs) == 1
        assert sigs[0].components["news"] > 0.5
        rows = load_raw(ledger_path)
        qualified = [r for r in rows if r["lifecycle"]["state"] == "QUALIFIED"]
        assert len(qualified) == 1
        assert qualified[0]["features"]["fundamentals"]["sentiment"] > 0
        assert "news" in qualified[0]["scoring"]["components"]


# -----------------------------------------------------------------
# Backtest integration
# -----------------------------------------------------------------

class TestBacktestIntegration:
    SYMBOLS = ["ALPHA", "BETA"]

    def _data(self):
        provider = SyntheticProvider(seed=11)
        return {sym: provider.fetch_ohlcv(sym, "1h", limit=1500) for sym in self.SYMBOLS}

    def _cfg(self) -> EngineConfig:
        cfg = EngineConfig()
        cfg.risk.min_score = 40.0
        return cfg

    def test_total_blackout_blocks_all_signals(self):
        data = self._data()
        cfg = self._cfg()
        strategies = [DonchianBreakout()]

        baseline = Backtester(strategies, cfg, calendar="crypto").run(data, "1h")
        assert baseline.signals_total > 0

        first = min(df.index[0] for df in data.values())
        last = max(df.index[-1] for df in data.values())
        span_hours = (last - first).total_seconds() / 3600.0 + 48
        cal = EventCalendar([CalendarEvent(
            ts=last.to_pydatetime(), name="ETERNAL", impact="high")])
        flt = FundamentalFilter(
            _enabled_cfg(blackout_pre_hours=span_hours, blackout_post_hours=48),
            news=NullNewsProvider(), calendar=cal,
        )
        filtered = Backtester(strategies, cfg, calendar="crypto",
                              fundamentals=flt).run(data, "1h")
        assert filtered.signals_total == 0
        assert len(filtered.trades) == 0

    def test_disabled_filter_is_bit_identical(self):
        data = self._data()
        cfg = self._cfg()
        strategies = [DonchianBreakout()]
        plain = Backtester(strategies, cfg, calendar="crypto").run(data, "1h")
        with_disabled = Backtester(strategies, cfg, calendar="crypto",
                                   fundamentals=FundamentalFilter.disabled()
                                   ).run(data, "1h")
        assert plain.signals_total == with_disabled.signals_total
        assert len(plain.trades) == len(with_disabled.trades)
        assert plain.equity.equals(with_disabled.equity)

    def test_file_news_provider_in_backtest_is_causal(self, tmp_path):
        """A news item dated after the data range must change nothing."""
        data = self._data()
        cfg = self._cfg()
        strategies = [DonchianBreakout()]
        last = max(df.index[-1] for df in data.values())

        path = str(tmp_path / "future_news.jsonl")
        _write_news_file(path, [{
            "ts": (last + pd.Timedelta(hours=5)).isoformat(),
            "title": "ALPHA exchange hacked, catastrophic crash, bankruptcy",
            "tags": ["ALPHA"],
        }])
        flt = FundamentalFilter(
            _enabled_cfg(news_provider="file", news_file=path),
            calendar=EventCalendar([]),
        )
        plain = Backtester(strategies, cfg, calendar="crypto").run(data, "1h")
        filtered = Backtester(strategies, cfg, calendar="crypto",
                              fundamentals=flt).run(data, "1h")
        assert plain.signals_total == filtered.signals_total
        assert plain.equity.equals(filtered.equity)
