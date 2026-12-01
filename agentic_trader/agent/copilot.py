from __future__ import annotations

import asyncio
import contextlib
import html
import logging
import math
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Iterable, Mapping
from dataclasses import dataclass, replace as dataclass_replace
from datetime import UTC, date, datetime, time as dt_time, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, cast
from uuid import uuid4

import pandas as pd

from agentic_trader.accounting.service import AccountLedgerService
from agentic_trader.agent.calendar import (
    ForexFactoryCalendar,
    StaticTier1Calendar,
    UnionTier1Calendar,
    macro_calendar_readiness,
)
from agentic_trader.agent.catalog_sources import (
    CatalogCardSource,
    CatalogDecision,
    CatalogRun,
    PeadDriftSource,
    pead_base_rate_block,
)
from agentic_trader.agent.copilot_graph import ask_copilot, create_copilot_graph
from agentic_trader.agent.earnings import (
    EarningsCalendarProtocol,
    NasdaqEarningsCalendar,
    earnings_blackout_reason,
    resolve_earnings,
)
from agentic_trader.agent.evaluator import LLMTradeEvaluation, RiskEvaluator
from agentic_trader.agent.filing_veto import filing_veto_evidence, filing_veto_exempt, journal_filings_block
from agentic_trader.agent.insider_watch import CARDED_THIS_SCAN, InsiderWatchSource, build_insider_watch_source
from agentic_trader.agent.llm_gate import (
    LLM_UNAVAILABLE_EARLIER_IN_SCAN,
    LLM_UNAVAILABLE_PREFIX,
    llm_unavailable_reason,
)
from agentic_trader.agent.macro_explainer import MacroExplainer
from agentic_trader.agent.news_context import NewsContextService, build_news_context_service, unavailable_block
from agentic_trader.agent.regime import (
    RegimeDetector,
    RegimeUnavailable,
    regime_journal_block,
    unavailable_regime_block,
)
from agentic_trader.agent.scan_journal import (
    AdmissionRefusal,
    RefusalKind,
    ScanFunnel,
    ScanNotice,
    append_scan_journal,
    llm_gate_unavailable_notice,
    regime_errors_text,
    regime_unavailable_gate,
    regime_unavailable_notice,
)
from agentic_trader.backtest import BacktestEngine, run_monte_carlo_simulation
from agentic_trader.broker import BaseBroker, OrderRequest, ReconciliationEvent, create_broker
from agentic_trader.config import AppConfig, ScanBudget, corporate_actions_live, news_live
from agentic_trader.constants import (
    BROKER_PRICE_TOLERANCE,
    BROKER_QUANTITY_TOLERANCE,
    DEFAULT_RESEARCH_SYMBOL,
    STREAM_RECONNECT_MULTIPLIER,
    AssetClass,
    AuditEventType,
    Direction,
    ExitReason,
    SignalStatus,
    StopAdjustmentReason,
    SystemStateKey,
    TimeInForce,
    executes_asset_class,
    normalize_asset_class,
)
from agentic_trader.data.corporate_actions import (
    AlpacaCorporateActionsSource,
    CorporateActionsLookup,
    between,
    position_note,
)
from agentic_trader.data.earnings_capture import EarningsCaptureStore, default_capture_directory
from agentic_trader.data.filings_capture import FilingsCaptureStore, FilingsLookup
from agentic_trader.data.market_data import ContractMarketData, MarketDataFetcher
from agentic_trader.data.pacing import RequestPacer
from agentic_trader.data.providers import BARS_UNAVAILABLE_ATTR, AlpacaDataProvider
from agentic_trader.diagnostics.readiness import HealthComponent, ReadinessService
from agentic_trader.execution.auto_entry import (
    ABANDONED_REASON,
    AUTO_ENTRY_KEY,
    AUTO_ENTRY_SOURCE_FACT,
    EXPIRED_REASON,
    NOT_PAPER_REASON,
    REJECTED_AT_SUBMISSION_REASON,
    REPRICED_REASON,
    AutoEntryAttempt,
    AutoEntryOutcome,
    ExpiredCard,
    ExpiryKind,
    attempt_reason,
    auto_entry_marker,
    auto_entry_status_line,
    not_placed_notice,
    outcome_after_call,
    sweep_reason,
)
from agentic_trader.execution.book_sizing import BookSizer, BookSizingDecision
from agentic_trader.execution.card_evidence import CardEvidence, CardStatsRepository, lookup
from agentic_trader.execution.card_policy import CardPolicyDecision, decide, journal_block
from agentic_trader.execution.closing import PositionCloseService
from agentic_trader.execution.durable import (
    EntryTrigger,
    EventKind,
    OrderObservation,
    RankedOutcome,
    ScanStatus,
    ScanTrigger,
    WorkKind,
    WorkStatus,
)
from agentic_trader.execution.engine import SlicedExecutionEngine
from agentic_trader.execution.entries import EntryExecutionService
from agentic_trader.execution.freshness import (
    REEVALUATE_SCAN_WAIT_SECONDS,
    TAP_CHECK_TIMEOUT_SECONDS,
    CardAssessment,
    CardOutcome,
    ExecutionReply,
    assess_card,
    effective_validity,
    reprice_quantity,
    round_to_tick,
    valid_until_from_provenance,
)
from agentic_trader.execution.lifetime_policy import (
    NATIVE_ENTRY_LIFETIME_KEY,
    entry_lifetime_of,
    native_entry_lifetime_marker,
)
from agentic_trader.execution.lifetimes import RestingCancelResult, TradeLifetimeService
from agentic_trader.execution.release_exit import NATIVE_SCOPE, ReleaseExitService, RunStatus
from agentic_trader.market.session import (
    ET_TZ,
    AlpacaCalendarProvider,
    CompositeMarketSessionProvider,
    next_regular_close_after,
)
from agentic_trader.notifier.outbox import NotificationDispatcher
from agentic_trader.notifier.telegram_bot import TelegramNotifier, format_terminal_card
from agentic_trader.options import OptionsDataFetcher, format_gex_telegram
from agentic_trader.pairs import PairEvaluation, PairsScreener, format_pairs_telegram
from agentic_trader.presentation.auto_entry_digest import format_auto_entry_digest
from agentic_trader.presentation.formatters import (
    ExecutionResultView,
    ManualCloseResultView,
    PanicReportView,
    PerformanceSummaryReport,
    PortfolioStatusReport,
    PositionsReport,
    PositionView,
    TelegramHtmlFormatter,
    TerminalFormatter,
)
from agentic_trader.presentation.scorecard import format_scorecard
from agentic_trader.research.alpha.evidence import load_forward_evidence
from agentic_trader.research.alpha.probe import PAPER_PROBE_TAG, is_paper_scope
from agentic_trader.research.alpha.shadow import AlphaShadowService
from agentic_trader.research.alpha.strategy import execution_policy_from_dict, policy_trails, trailing_price
from agentic_trader.research.apriori.pead_base_rate import BaseRateUnavailable, load_pead_base_rate
from agentic_trader.research.apriori.watch_contract import INSIDER_WATCH_STRATEGY_ID
from agentic_trader.research.pooled.entry import REPO_ROOT
from agentic_trader.research.setups.card_stats import CardStatsSnapshot
from agentic_trader.research.setups.card_stats_worker import in_scan_window
from agentic_trader.research.setups.net_excess import NET_EXCESS_UNIT
from agentic_trader.research.setups.ranker import (
    cached_ranker,
    finite_or_none,
    last_completed_session,
    live_cross_section,
    setup_features,
    shadow_blocks,
)
from agentic_trader.research.setups.scorecard import build_scorecard, scorecard_due, scorecard_key
from agentic_trader.research.setups.sources import build_bar_source
from agentic_trader.resilience.reads import DEFAULT_READ_WORKERS, BoundedReadExecutor
from agentic_trader.risk import (
    EntryIntent,
    RiskLimits,
    corporate_action_block,
    entry_session_open,
    normalize_symbol,
    per_trade_risk,
    per_trade_risk_budget,
    regime_breakout,
    required_reward_risk,
    requires_account_risk,
    reward_risk,
    risk_capital,
)
from agentic_trader.runtime import RUN_ID
from agentic_trader.screeners.coverage import coverage_exclusions
from agentic_trader.screeners.dynamic_universe import (
    AssetInfo,
    DynamicSelection,
    DynamicUniverseSource,
    ScreenerEntry,
    StaticReference,
    dollar_volume_threshold,
    liquidity_gate,
    select_dynamic,
    static_reference,
    synthetic_contract,
)
from agentic_trader.screeners.earnings_drift import EarningsDriftService, unscheduled_decision_time
from agentic_trader.screeners.strategies import StrategyEngine
from agentic_trader.storage.alpha import AlphaRepository
from agentic_trader.storage.corporate_actions import CorporateActionsStore
from agentic_trader.storage.db import SignalDatabase
from agentic_trader.storage.ledger import LedgerStore
from agentic_trader.storage.lifetimes import LifetimeRepository
from agentic_trader.telemetry import MetricsServer, global_metrics
from agentic_trader.transport.alpaca import BoundedCorporateActionsClient, BoundedTradingClient


logger = logging.getLogger("copilot")

# Every dynamic suggestion-universe name shares this one correlation group for the
# scan's per-group card cap, as does any card recorded today with `dynamic: true`.
DYNAMIC_CORRELATION_GROUP = "dynamic"
# One bound on a suggestion scan's screener and asset-list reads (it holds the scan lock).
DYNAMIC_UNIVERSE_TIMEOUT_SECONDS = 60.0
# One bound on a catalog source's session preparation, e.g. the 10:35 scan's PEAD drift (calendar
# and bar reads, also under the scan lock and before the native fetch); exceeding it is an
# unavailable session.
DRIFT_PREPARE_TIMEOUT_SECONDS = 60.0
# A native candidate skipped because its (contract, strategy) already has a live PENDING card; only
# under card_policy.validity == "next_session_close", where a card can outlive the duplicate window.
LIVE_CARD_PENDING = "live card pending"
BROAD_INDEX_REASON = "broad index ETF: excluded from native cards (scan.broad_index_etfs)"
# `/scan SYMBOL` of an unconfigured equity: its dynamic source, and how old the journaled
# suggestion-scan liquidity reference it is gated against may be.
OPERATOR_DYNAMIC_SOURCE = "operator"
OPERATOR_REFERENCE_MAX_AGE = timedelta(days=7)
# The paper auto-entry digest goes out this long after the regular session close.
AUTO_ENTRY_DIGEST_DELAY = timedelta(minutes=15)
# An operator scan request that arrives after daemon shutdown began: its task would never be
# cancelled or awaited (``cancel_background_scans`` already ran), so it is refused instead.
SHUTTING_DOWN_TEXT = "Daemon is shutting down; try again after restart."
# `select_dynamic` reason codes a single operator entry can hit, as an operator refusal
# (its price is unknown, it is never a configured key and one entry never exceeds a cap).
_DYNAMIC_FILTER_PHRASES = {
    "shape": "not a plain US equity symbol (1-5 letters)",
    "crypto_prefix": "the symbol is routed as crypto",
    "asset_missing": "not an active Alpaca US equity",
    "asset_class": "not a US equity",
    "inactive": "not an active asset",
    "untradable": "not tradable at Alpaca",
    "exchange": "not listed on a major US exchange",
    "instrument": "warrant/right/unit or volatility/option-income product",
    "leveraged": "leveraged/inverse fund",
}
# Why a single-name operator scan dropped its dynamic name before strategy scanning. Such a
# scan fetches no coverage reference (the coverage gate is skipped, as for Re-evaluate) and
# always carries a journaled reference, so "coverage" and "no_reference" cannot occur.
_DYNAMIC_EXCLUSION_PHRASES = {
    "fetch_failed": "market data unavailable",
    "insufficient_bars": "fewer than 20 completed daily bars",
    "dollar_volume": "below the liquidity threshold",
    "price": "below the minimum price",
    "gate_error": "the liquidity gate failed; see logs",
}


def _frame_attr(data: Any, frame_name: str, key: str) -> Any:
    """``key`` from the attrs of ``data.<frame_name>``, or None when the frame is absent or carries none."""
    return getattr(getattr(data, frame_name, None), "attrs", {}).get(key)


def _bars_unavailable(data: Any) -> bool:
    """True when a bar read for this dataset failed (a daily or hourly frame carries the marker)."""
    return bool(_frame_attr(data, "daily", BARS_UNAVAILABLE_ATTR) or _frame_attr(data, "hourly", BARS_UNAVAILABLE_ATTR))


class ScanBusyError(RuntimeError):
    """A bounded wait for the scan lock expired: another scan is still running."""


@dataclass(frozen=True)
class OperatorDynamicName:
    """One unconfigured equity an operator asked to scan, already through ``select_dynamic``.

    ``reference`` is rebuilt from the latest journaled suggestion-scan liquidity
    reference, so the scan's own ``liquidity_gate`` decides without static bars.
    """

    selection: DynamicSelection
    asset: AssetInfo
    reference: StaticReference


class _LazyBarSource:
    """The scan's raw-bar provider, built on the first book-sizing fetch and never otherwise.

    Tests and dry runs that never fetch outside the scan's datasets never construct a client.
    """

    def __init__(self, config: AppConfig) -> None:
        self._config = config
        self._provider: AlpacaDataProvider | None = None

    def fetch_daily_many(self, *args: Any, **kwargs: Any) -> Any:
        if self._provider is None:
            self._provider = build_bar_source(self._config)
        return self._provider.fetch_daily_many(*args, **kwargs)


class TradingCopilot:
    """Core autonomous trading copilot orchestrating universe scanning, risk evaluation,

    broker order execution, real-time trade monitoring, and metrics exposition.
    """

    def __init__(
        self,
        config: AppConfig,
        db: SignalDatabase | None = None,
        *,
        broker: BaseBroker | None = None,
        data_fetcher: MarketDataFetcher | None = None,
        notifier: TelegramNotifier | None = None,
        close_service: PositionCloseService | None = None,
        entry_service: EntryExecutionService | None = None,
        lifetime_service: TradeLifetimeService | None = None,
        outbox: NotificationDispatcher | None = None,
        ledger: AccountLedgerService | None = None,
        alpha_repository: AlphaRepository | None = None,
        dynamic_universe: DynamicUniverseSource | None = None,
        earnings_drift: EarningsDriftService | None = None,
        card_stats: CardStatsRepository | None = None,
        corporate_actions: CorporateActionsStore | None = None,
        filings_capture: FilingsCaptureStore | None = None,
        news_context: NewsContextService | None = None,
        book_sizer: BookSizer | None = None,
        bar_source: AlpacaDataProvider | None = None,
    ):
        self._dry_run_directory: TemporaryDirectory[str] | None = None
        self._reconciliation_lock = asyncio.Lock()
        self._reconciliation_errors: list[str] = []
        self.config = config
        self.db = db if db is not None else SignalDatabase(db_url=config.resolved_db_url, config=config)
        if data_fetcher is not None:
            self.data_fetcher = data_fetcher
        else:
            # One dedicated, scan-sized read-capacity pool, owned by the copilot for its
            # lifetime; MarketDataFetcher never constructs its own (that would leak a
            # ThreadPoolExecutor per ad hoc fetcher construction elsewhere, e.g. backtests).
            # Headroom over scan_concurrency: bar reads can hold every scan slot for their
            # full deadline while price reads (which still cascade) and the one-minute
            # position monitor still need slots of their own.
            self._scan_read_executor = BoundedReadExecutor(
                workers=2 * config.market_data.scan_concurrency + DEFAULT_READ_WORKERS
            )
            self.data_fetcher = MarketDataFetcher(config=config, read_executor=self._scan_read_executor)
        self.broker: BaseBroker = (
            broker if broker is not None else create_broker(config=config, data_fetcher=self.data_fetcher)
        )
        self.close_service = close_service if close_service is not None else PositionCloseService(self.broker, self.db)
        self.alpha_repository = (
            alpha_repository
            if alpha_repository is not None
            else AlphaRepository(self.db.workflows, policy=self.config.alpha_pipeline)
        )
        self.alpha_shadow = AlphaShadowService(self.alpha_repository)
        # Read side of the daemon's daily card statistics; tests inject a fake with a fixed snapshot.
        self.card_stats = card_stats if card_stats is not None else CardStatsRepository(self.db.workflows)
        # Corporate-action captures (docs/corporate-actions.md); the daemon's worker writes, scans and reports read.
        self.corporate_actions = (
            corporate_actions
            if corporate_actions is not None
            else CorporateActionsStore(self.db.workflows, max_actions=config.corporate_actions.max_actions)
        )
        # Filing-veto captures (data/filings_capture.py); the daemon's worker writes, scans and taps read.
        self.filings_capture = (
            filings_capture if filings_capture is not None else FilingsCaptureStore(self.db.workflows)
        )
        # News as measured context (docs/news-context.md): a per-scan fetch and scorer, None when off or without keys.
        self.news_context: NewsContextService | None = (
            news_context
            if news_context is not None
            else (build_news_context_service(config) if news_live(config) else None)
        )
        # Book-aware sizing: the sizer asks for its raw-bar provider only when a scan needs bars
        # outside its own datasets, so construction (and every dry run) never builds a client.
        self.book_sizer = (
            book_sizer
            if book_sizer is not None
            else BookSizer(
                config.book_sizing,
                # The sizer only calls `fetch_daily_many`, which the lazy source provides.
                bar_source if bar_source is not None else cast("AlpacaDataProvider", _LazyBarSource(config)),
                portfolio_cash=config.portfolio.cash,
                min_units=config.sizing.min_shares,
            )
        )
        self.strategy_engine = StrategyEngine(config)
        # Read-only screener/asset access for the scheduled suggestion scan's dynamic names.
        self.dynamic_universe: DynamicUniverseSource | None = dynamic_universe
        self._dynamic_universe_error: str | None = None
        if dynamic_universe is None and config.universe.dynamic.enabled:
            try:
                self.dynamic_universe = DynamicUniverseSource(config)
            except Exception as exc:
                # Missing credentials must not stop the daemon: every suggestion scan
                # then reports the dynamic universe unavailable and scans statically.
                self._dynamic_universe_error = f"{type(exc).__name__}: {exc}"
                logger.warning(
                    "Dynamic universe source unavailable: %s",
                    self._dynamic_universe_error,
                    extra={"event": "dynamic_universe_unavailable", "error": self._dynamic_universe_error},
                )
        self.static_calendar = StaticTier1Calendar.load(
            config.risk.macro_calendar_path, config.risk.macro_calendar_sha256
        )
        # The one tier-1 calendar every lockout site reads: the static schedule is authoritative and the
        # ForexFactory feed adds unscheduled releases (agentic_trader.agent.calendar.UnionTier1Calendar).
        self.calendar: UnionTier1Calendar = UnionTier1Calendar(
            self.static_calendar, ForexFactoryCalendar(), unknown_policy=config.risk.macro_calendar_unknown
        )
        self.earnings_calendar: EarningsCalendarProtocol = NasdaqEarningsCalendar()
        self.regime_detector = RegimeDetector(config=config.regime)
        alpaca_client = getattr(self.broker, "client", None)
        if (
            alpaca_client is None
            and config.alpaca_api_key
            and config.alpaca_api_secret
            and not config.alpaca_api_key.startswith("your_")
        ):
            try:
                alpaca_client = BoundedTradingClient(
                    request_timeout=config.market_data.timeout_seconds,
                    api_key=config.alpaca_api_key,
                    secret_key=config.alpaca_api_secret,
                    paper=config.alpaca_paper,
                )
            except Exception as e:
                logger.debug("Could not initialize read-only Alpaca client for calendar: %s", e)

        self.session_provider = CompositeMarketSessionProvider(
            config=config,
            alpaca_client=alpaca_client,
        )
        self.lifetime_service = (
            lifetime_service
            if lifetime_service is not None
            else TradeLifetimeService(
                LifetimeRepository(self.db.workflows),
                self.broker,
                self.close_service,
                config=config.execution,
                # A strict broker calendar, never the composite's silent
                # Alpaca->Finnhub->deterministic fallback: a read failure here must
                # surface as a lifecycle review, never a guessed holiday calendar.
                calendar=AlpacaCalendarProvider(trading_client=alpaca_client) if alpaca_client is not None else None,
            )
        )
        # The release exit (execution/release_exit.py): one journaled pass per New York trading day shortly
        # before the close, on the lifetime service's broker calendar and the blackout's earnings calendar.
        # One capture store: the release exit and the earnings blackout (scan and tap) read the same journal.
        self.earnings_captures = EarningsCaptureStore(self.db.workflows, default_capture_directory())
        self.release_exit = ReleaseExitService(
            config.release_exit,
            self.db,
            close_service=self.close_service,
            earnings=self.earnings_calendar,
            captures=self.earnings_captures,
            calendar=getattr(self.lifetime_service, "calendar", None),
            scope_of=self._release_exit_scope,
            # Each close holds the lock every other daemon close path holds (monitor, /close, /flatten).
            close_guard=lambda: self._reconciliation_lock,
        )
        # The PEAD catalog probe's drift source for the 10:35 suggestion scan. Construction
        # reads the frozen entry file only; every provider read happens inside a scan.
        self.pead_source = PeadDriftSource(earnings_drift, base_rate=self._pead_base_rate_block(config))
        # Every catalog card source the scheduled suggestion scan decides, in carding order.
        self.catalog_sources: list[CatalogCardSource[Any]] = [self.pead_source]
        if earnings_drift is None and config.apriori.enabled:
            try:
                equity = normalize_asset_class(AssetClass.EQUITY)
                static_symbols = sorted(
                    contract
                    for contract, info in config.contracts.items()
                    if normalize_asset_class(str(info.asset_class)) == equity
                )
                self.earnings_drift = EarningsDriftService(
                    Path(config.apriori.pead_entry_path),
                    earnings=self.earnings_calendar,
                    calendar=self.session_provider.calendar,
                    bars=AlpacaDataProvider(
                        api_key=config.alpaca_api_key,
                        api_secret=config.alpaca_api_secret,
                        feed="sip",
                        request_timeout=config.market_data.timeout_seconds,
                    ),
                    static_symbols=static_symbols,
                )
            except Exception as exc:
                # A missing entry file must not stop the daemon: native cards continue and
                # the 10:35 scan simply has no drift source.
                self._earnings_drift_error = f"{type(exc).__name__}: {exc}"
                logger.warning(
                    "PEAD drift source unavailable: %s",
                    self._earnings_drift_error,
                    extra={"event": "earnings_drift_unavailable", "error": self._earnings_drift_error},
                )
        if self.earnings_drift is not None:
            unscheduled = unscheduled_decision_time(
                self.earnings_drift.decision_time_et, config.scheduler.suggestion_scan_times_et
            )
            if unscheduled:
                logger.warning(
                    unscheduled,
                    extra={
                        "event": "pead_decision_time_unscheduled",
                        "decision_time_et": self.earnings_drift.decision_time_et,
                    },
                )
        # Insider watch cards (unvalidated; tap-only unless execution.auto_entry_catalog lists insider_watch) at the same 10:35 decision. Construction reads the
        # frozen entry and protocol files only; the archive and every provider read happen inside a scan.
        self.insider_watch_source: InsiderWatchSource | None = None
        if config.insider_watch.enabled:

            def watch_clients() -> tuple[AlpacaDataProvider, AlpacaCorporateActionsSource]:
                bars = AlpacaDataProvider(
                    api_key=config.alpaca_api_key,
                    api_secret=config.alpaca_api_secret,
                    feed="sip",
                    request_timeout=config.market_data.timeout_seconds,
                )
                actions = AlpacaCorporateActionsSource(
                    BoundedCorporateActionsClient(
                        config.alpaca_api_key,
                        config.alpaca_api_secret,
                        request_timeout=config.market_data.timeout_seconds,
                        raw_data=True,
                    ),
                    pacer=RequestPacer(config.corporate_actions.max_requests_per_minute),
                    chunk_size=config.corporate_actions.chunk_size,
                )
                return bars, actions

            self.insider_watch_source = build_insider_watch_source(
                config,
                self.db.workflows,
                repo_root=REPO_ROOT,
                calendar=self.session_provider.calendar,
                clients=watch_clients,
            )
            self.catalog_sources.append(self.insider_watch_source)
            watch_time = self.insider_watch_source.decision_time_et
            if watch_time not in config.scheduler.suggestion_scan_times_et:
                logger.warning(
                    "Insider watch decision time %s New York is not a scheduled suggestion scan time "
                    "(scheduler.suggestion_scan_times_et: %s); no watch card will be decided.",
                    watch_time,
                    ", ".join(config.scheduler.suggestion_scan_times_et) or "none",
                    extra={"event": "insider_watch_decision_time_unscheduled", "decision_time_et": watch_time},
                )
        self.evaluator = RiskEvaluator(
            config,
            calendar=self.calendar,
            regime_detector=self.regime_detector,
            data_fetcher=self.data_fetcher,
            session_provider=self.session_provider,
            earnings_calendar=self.earnings_calendar,
            earnings_captures=self.earnings_captures,
        )
        self.execution_engine = SlicedExecutionEngine(config=self.config)
        self.options_fetcher = OptionsDataFetcher(
            risk_free_rate=config.options.risk_free_rate,
            cache_ttl_seconds=config.options.cache_ttl_seconds,
        )
        self.pairs_screener = PairsScreener(
            data_fetcher=self.data_fetcher,
            config=self.config.pairs,
        )
        self.copilot_graph = None
        if getattr(config, "copilot_chat_enabled", True):
            try:
                self.copilot_graph = create_copilot_graph(self)
            except Exception as e:
                logger.warning(f"Could not pre-compile LangGraph conversational copilot: {e}")

        self.notifier = (
            notifier
            if notifier is not None
            else TelegramNotifier(
                settings=config.telegram,
                environment=config.environment,
                bot_token=config.telegram_bot_token,
                chat_id=config.telegram_chat_id,
                db=self.db,
                portfolio_cash=config.portfolio.cash,
                execution_mode=config.execution_mode,
                status_provider=self.get_status_text_html,
                scan_runner=self.run_scan_summary_html,
                positions_provider=self.get_positions_summary_html,
                close_handler=self.close_position_manual,
                flatten_handler=self.flatten_positions,
                cancel_handler=self.cancel_resting_entry,
                execute_handler=self.execute_signal_by_id,
                reevaluate_handler=self.reevaluate_signal,
                symbol_scan_handler=self.request_symbol_scan,
                perf_provider=self.get_performance_summary_html,
                macro_provider=self.get_macro_summary_html,
                explain_macro_provider=self.get_explain_macro_html,
                alphas_provider=self.get_alphas_summary_html,
                backtest_runner=self.run_backtest_summary_html,
                backtest_lookback=self.config.backtest.lookback,
                gex_provider=self.run_gex_summary_html,
                pairs_provider=self.run_pairs_summary_html,
                panic_handler=self.emergency_panic_halt,
                resume_handler=self.resume_trading,
                chat_handler=self.ask_copilot,
            )
        )
        self.ledger = (
            ledger
            if ledger is not None
            else (
                AccountLedgerService(
                    self.broker,
                    LedgerStore(self.db.workflows),
                    config.accounting,
                    corporate_actions=self.corporate_actions,
                )
                if self.broker.supports_activity_ledger
                else None
            )
        )
        self.entry_service = (
            entry_service
            if entry_service is not None
            else EntryExecutionService(
                config,
                self.db.workflows,
                self.broker,
                self.execution_engine,
                self._entry_macro_check,
                ledger=self.ledger,
            )
        )
        self.outbox = (
            outbox if outbox is not None else NotificationDispatcher(self.db.workflows, self.notifier, config.execution)
        )
        self.metrics = global_metrics
        self.readiness = ReadinessService(
            self.db.workflows,
            config,
            self.metrics,
            accounting_enabled=self.ledger is not None,
            alpha_registry_report=lambda: self.alpha_repository.status(run_id=RUN_ID),
            card_stats_enabled=True,  # the daemon always runs the card-statistics worker
            corporate_actions_enabled=corporate_actions_live(config),
            insider_capture_enabled=config.insider_watch.enabled,
            earnings_capture_enabled=config.earnings_capture.enabled,
            filings_capture_enabled=config.filing_veto.capture,
            macro_calendar=lambda now: macro_calendar_readiness(
                self.static_calendar.state(now),
                renewal_days=config.risk.macro_calendar_renewal_days,
                unknown_policy=config.risk.macro_calendar_unknown,
            ),
            stream_connected=(lambda: self.broker.trade_stream_connected)
            if self.broker.supports_trade_stream
            else None,
        )
        self.metrics_server = (
            MetricsServer(
                host=config.telemetry.metrics_host,
                port=config.telemetry.metrics_port,
                collector=self.metrics,
                readiness=self.readiness.report,
            )
            if config.telemetry.metrics_enabled
            else None
        )
        self.is_halted: bool = False
        self.halt_reason: str | None = None
        self.last_scan_summary: dict[str, Any] = {}
        self._session_scan_stats: dict[str, list[dict[str, Any]]] = {}
        self._shutdown_event = asyncio.Event()
        self._scan_lock = asyncio.Lock()
        # Serializes the paper auto-entry sweep (the suggestion job's call and the interval job). The set
        # holds this process's attempted cards, so a failed attempt journal never leads to a second attempt.
        self._auto_entry_lock = asyncio.Lock()
        self._auto_entry_attempted: set[int] = set()
        self._digest_calendar_warned: set[date] = set()
        # Strong references to background operator scans (card re-evaluations and
        # `/scan SYMBOL`), so they are never garbage-collected; shutdown cancels them all.
        self.background_scan_tasks: set[asyncio.Task[None]] = set()

    async def ask_copilot(self, query: str, chat_id: str | int = "default") -> str:
        """Handle a natural language conversational turn through the LangGraph copilot."""
        if not self.copilot_graph:
            try:
                self.copilot_graph = create_copilot_graph(self)
            except Exception as e:
                logger.error(f"Failed to create copilot graph on demand: {e}")
                return f"❌ Conversational copilot unavailable: {e}"
        return await ask_copilot(
            self.copilot_graph,
            query=query,
            chat_id=chat_id,
            execution_mode=self.config.execution_mode,
        )

    async def check_halt_state(self) -> bool:
        """Check persistent database state for emergency trading halt."""
        state_val = await self.db.get_state(SystemStateKey.TRADING_HALTED)
        if state_val and state_val.lower() in ("true", "1", "yes"):
            self.is_halted = True
            self.halt_reason = (
                await self.db.get_state(SystemStateKey.TRADING_HALT_REASON) or "Emergency Kill Switch Engaged"
            )
        else:
            self.is_halted = False
            self.halt_reason = None
        if self.metrics:
            self.metrics.set_gauge(
                "copilot_trading_halted",
                1.0 if self.is_halted else 0.0,
                help_text="1 if trading is halted by emergency kill switch, 0 otherwise",
            )
        return self.is_halted

    @property
    def scan_running(self) -> bool:
        """True while any ``run_scan`` (suggestion, swing, intraday or operator) holds the scan lock."""
        return self._scan_lock.locked()

    @contextlib.asynccontextmanager
    async def _hold_scan_lock(self, timeout: float | None) -> AsyncIterator[None]:
        """Hold the scan lock; with ``timeout``, give up waiting with ``ScanBusyError``."""
        if timeout is None:
            await self._scan_lock.acquire()
        else:
            try:
                async with asyncio.timeout(timeout):
                    await self._scan_lock.acquire()
            except TimeoutError:
                raise ScanBusyError(f"A scan is still running after {timeout:g}s") from None
        try:
            yield
        finally:
            self._scan_lock.release()

    def session_start_et(self, now: datetime | None = None) -> datetime:
        """New York midnight of the current New York date: the per-session card budget's window."""
        current = (now or datetime.now(UTC)).astimezone(ET_TZ)
        return datetime.combine(current.date(), dt_time(0, 0), ET_TZ)

    def correlation_groups_of(self, symbol: str) -> set[str]:
        """Configured correlation groups this symbol belongs to, matching root and slashed spellings."""
        keys = {symbol.upper(), symbol.strip("/").upper()}
        groups = set()
        for name, members in self.config.portfolio.correlation_groups.items():
            norm = {m.strip("/").upper() for m in members} | {m.upper() for m in members}
            if keys & norm:
                groups.add(name)
        return groups

    def _scan_groups(self, symbol: str, *, dynamic: bool) -> set[str]:
        """Groups for the scan's per-group card cap: configured groups, plus ``dynamic`` for a dynamic name."""
        groups = self.correlation_groups_of(symbol)
        return groups | {DYNAMIC_CORRELATION_GROUP} if dynamic else groups

    @property
    def earnings_drift(self) -> EarningsDriftService | None:
        """The PEAD catalog source's service (None when disabled or unbuilt)."""
        return self.pead_source.service

    @earnings_drift.setter
    def earnings_drift(self, service: EarningsDriftService | None) -> None:
        self.pead_source.service = service

    @property
    def _earnings_drift_error(self) -> str | None:
        """Why the PEAD service failed to build, or None."""
        return self.pead_source.service_error

    @_earnings_drift_error.setter
    def _earnings_drift_error(self, error: str | None) -> None:
        self.pead_source.service_error = error

    @staticmethod
    def _today_et() -> date:
        """The current New York date: the session a catalog decision is dated by."""
        return datetime.now(UTC).astimezone(ET_TZ).date()

    @staticmethod
    def _catalog_lifetime_resolves(alpha_policy: Mapping[str, Any] | None) -> bool:
        """Whether a catalog card's policy declares an entry lifetime the one resolver reads (never raises)."""
        try:
            return entry_lifetime_of({"alpha_policy": alpha_policy}) is not None
        except ValueError:
            return False

    def _catalog_strategy_ids(self) -> frozenset[str]:
        return frozenset(source.strategy_id for source in self.catalog_sources)

    def _release_exit_scope(self, position: Mapping[str, Any]) -> str:
        """A tracked position's release-exit scope: ``native``, or the exempt kind that keeps its own exits.

        A catalog card is its source's id (``pead``, ``insider_watch``; a watch position stays exempt while its
        source is disabled), then a paper probe (``probe``), then an alpha-versioned card (``alpha``).
        """
        catalog = {INSIDER_WATCH_STRATEGY_ID: "insider_watch"} | {
            source.strategy_id: source.source_id for source in self.catalog_sources
        }
        strategy = position.get("strategy")
        if strategy in catalog:
            return catalog[strategy]
        provenance = position.get("decision_provenance")
        if isinstance(provenance, Mapping) and provenance.get(PAPER_PROBE_TAG):
            return "probe"
        if position.get("alpha_policy") or position.get("alpha_version"):
            return "alpha"
        return NATIVE_SCOPE

    def _counts_as_dynamic(self, row: Mapping[str, Any]) -> bool:
        """Whether a card recorded today counts toward the ``dynamic`` group.

        A catalog card (PEAD drift) is selected by its event calendar, never by the screener,
        so it never counts, even if its provenance were ever tagged dynamic.
        """
        return bool(row.get("dynamic", False)) and row.get("strategy") not in self._catalog_strategy_ids()

    @staticmethod
    def _pead_base_rate_block(config: AppConfig) -> dict:
        """The PEAD card's base-rate block, loaded once; any failure is a warning and an ``unavailable`` block."""
        rate = None
        try:
            rate = load_pead_base_rate(config.apriori.pead_base_rate_path, config.apriori.pead_base_rate_sha256)
        except BaseRateUnavailable as exc:
            logger.warning(
                "PEAD base rate unavailable; the card renders without it",
                extra={"event": "pead_base_rate_unavailable", "reason": str(exc)},
            )
        return pead_base_rate_block(rate, config.apriori.pead_base_rate_sha256 if rate is not None else None)

    @staticmethod
    def _dynamic_tag(contract: str, dynamic_sources: Mapping[str, str]) -> dict[str, Any]:
        """Provenance/journal keys marking a dynamic name; absent (empty) for a static one."""
        source = dynamic_sources.get(contract)
        return {"dynamic": True, "dynamic_source": source} if source is not None else {}

    @staticmethod
    def _setup_quality(candidate: Any) -> float:
        """A candidate's ranking score; screeners that predate ``setup_quality`` rank last."""
        return float(getattr(candidate, "setup_quality", 0.0) or 0.0)

    @classmethod
    def _runner_up(cls, candidate: Any, reason: str) -> dict[str, Any]:
        return {
            "contract": candidate.contract,
            "strategy": candidate.strategy,
            "direction": candidate.direction,
            "setup_quality": cls._setup_quality(candidate),
            "reason": reason,
        }

    @staticmethod
    def _news_block(evaluation: Any) -> dict[str, Any] | None:
        """The evaluation's news block as recorded (already JSON-safe), or None when the scan computed none."""
        block = getattr(evaluation, "news_context", None)
        return dict(block) if isinstance(block, dict) else None

    @staticmethod
    def _llm_block(evaluation: Any) -> dict[str, Any] | None:
        """The evaluation's recorded LLM verdict with finite prices, or None when the LLM did not decide.

        Always the verdict's nine keys: the decision (``approved``, ``rejection_reason``, ``stop_loss``,
        ``take_profit``, ``applied``), the gate's identity (``model``, ``prompt_sha256``) and its failure
        (``error``, a type name; ``malformed``). A verdict without the last four (recorded before them, or a
        test double) gets null identity, no error and ``malformed`` false. ``record_signal`` encodes
        provenance with ``allow_nan=False``; an evaluation object without the attribute (older shapes, test
        doubles) has no verdict.
        """
        verdict = getattr(evaluation, "llm_verdict", None)
        if not isinstance(verdict, dict):
            return None

        def price(value: Any) -> float | None:
            # Evidence only: a malformed price is recorded as absent, never allowed to fail the scan.
            try:
                return finite_or_none(value)
            except TypeError, ValueError:
                return None

        def text(value: Any) -> str | None:
            return None if value is None else str(value)

        return {
            "approved": bool(verdict.get("approved")),
            "rejection_reason": text(verdict.get("rejection_reason")),
            "stop_loss": price(verdict.get("stop_loss")),
            "take_profit": price(verdict.get("take_profit")),
            "applied": bool(verdict.get("applied")),
            "model": text(verdict.get("model")),
            "prompt_sha256": text(verdict.get("prompt_sha256")),
            "error": text(verdict.get("error")),
            "malformed": bool(verdict.get("malformed")),
        }

    async def run_scan(
        self,
        use_llm: bool = True,
        dry_run: bool = False,
        asset_class: str = "all",
        symbols: list[str] | None = None,
        bypass_session_filter: bool = False,
        strategy: str | None = None,
        strategy_mode: str | None = None,
        timeframe: str | None = None,
        include_fifteen_min: bool | None = None,
        budget: ScanBudget = ScanBudget.SESSION,
        shadow_evidence: bool = False,
        dedup_exempt_setups: frozenset[tuple[str, str, str | None, str | None]] = frozenset(),
        scan_lock_timeout: float | None = None,
        operator_dynamic: OperatorDynamicName | None = None,
        scheduled_time_et: str | None = None,
        scheduled_at: datetime | None = None,
        trigger: ScanTrigger = ScanTrigger.OPERATOR_SCAN,
    ) -> dict[str, Any] | None:
        """Scan, rank and record cards; returns the scan summary, or None when the scan did not run.

        The order: scan lock, registry snapshot, halt, session gate, idle check, macro lockout, regime
        read, dynamic universe, drift preparation, selection, fetch, collect, rank, send or journal. The
        idle check ends an unrestricted scan whose configured contracts select nothing (dynamic and drift
        names count only while the equity session is open) before any calendar, macro or bar read, and
        journals nothing; a restricted scan keeps its selection and its reply's skip reason. A
        lockout-gated scan makes no regime read. A regime read that raises ends the scan:
        a non-dry unrestricted budgeted scan journals ``status: regime_unavailable`` with the New York
        date's one ``regime-unavailable`` notice (queued only by a scheduled suggestion scan), SCAN
        readiness goes not ready, and the gated summary (``gate_reason``) feeds the digest and the
        Telegram ``/scan`` reply.

        ``shadow_evidence`` is set only by the scheduled suggestion-scan job
        (``make_suggestion_scan``): it gates the shadow ranker block, PEAD drift preparation and
        the dynamic suggestion universe; the ranked-candidate journal is independent of it. The daemon's
        swing scan and an operator/Telegram scan never set it, even though they may
        otherwise share this scan's shape (no symbols, no timeframe).

        ``trigger`` names the caller in the ranked-candidate journal. Every unrestricted
        non-dry scan with a budget that passes the idle check journals ``scan_candidates_ranked``
        once (suggestion, swing and operator scans alike), a zero-candidate scan included, with
        its collect ``funnel`` (``ScanFunnel``); only the shadow block is suggestion-only. It never
        changes ranking, budgets, sending or the card policy.

        ``budget=ScanBudget.JOURNAL_ONLY`` (the daemon's swing and intraday jobs) collects and ranks as any
        budgeted scan does, then journals every native candidate with outcome ``journal_only`` and sends
        nothing: no shadow ranker, book preparation, ``card_stats`` read, card policy, news, budget read,
        LLM, ``record_signal`` or outbox item, and no PEAD drift. It still observes SCAN readiness and
        monitors positions. ``ScanBudget.NONE`` still means no limits and still sends.

        The LLM gate fails closed (docs/superpowers/specs/2026-10-27-llm-gate-hygiene-design.md): a native
        candidate whose gate errored is journaled ``llm_unavailable`` and never recorded or notified. The first
        error opens this scan's breaker: every later candidate that would call the gate gets the error result
        without a call (``LLMUnavailableEarlierInScan``), still spending the LLM budget; a catalog card is sent
        as labelled commentary. The summary counts ``llm_vetoed`` and ``llm_unavailable`` for the digest. A non-dry
        scheduled suggestion scan whose breaker opens queues the New York date's one ``llm-gate-unavailable``
        notice in its journal event's transaction; no other scan queues it. Only a native card the gate approved
        (applied, approved, no error) is marked for paper auto-entry.

        ``dedup_exempt_setups`` skips the recent-duplicate rule for exactly those
        ``(contract, strategy, timeframe, alpha_version)`` setups: an operator's explicit
        re-evaluation of the one expired card, never its contract's other setups.
        ``scan_lock_timeout`` bounds the wait for a running scan; ``ScanBusyError`` is
        raised, before anything else happens, when it is exceeded.

        ``operator_dynamic`` (``/scan SYMBOL`` of an unconfigured equity, with
        ``symbols=[SYMBOL]``) adds that one name as a dynamic name: a synthetic contract,
        the dynamic fetch and liquidity gating (median dollar volume against its journaled
        reference, at least 20 completed daily bars), native strategies only and the
        ``dynamic`` group. Like Re-evaluate, a single-name scan fetches no
        ``coverage_reference_symbol``, so the bar-coverage gate is skipped. Even under the
        NONE budget the name shares the one-dynamic-card-per-session cap. It journals no
        ``dynamic_universe_built``.

        ``scheduled_time_et`` is the configured New York time of the scheduled suggestion
        scan. Only that full-universe scan at the PEAD entry's decision time (10:35)
        prepares drift candidates (``EarningsDriftService``): they skip ``setup_quality``
        ranking and the shadow journal, spend their own derived per-session budget (never
        the native one, nor the LLM budget; the LLM writes commentary only) and every
        decision is journaled as one ``pead_decision`` event.

        ``scheduled_at`` is the instant that scheduled slot was due. The frozen study
        entered at the decision time's prices, so a scan reaching its drift decision point
        more than ``apriori.max_drift_lateness_seconds`` later (a late wake, a long
        scan-lock wait) prepares no drift candidates and journals the decision ``skipped``
        (``late decision: N min after HH:MM NY``). None applies no lateness bound.
        """
        async with self._hold_scan_lock(scan_lock_timeout):
            self.last_scan_summary = {}
            if dry_run:
                # A dry scan owns an empty simulated portfolio and sends nothing; it must
                # neither read nor spend the live session's card budget.
                budget = ScanBudget.NONE
            if not dry_run:
                # Durable visibility only; snapshot() already excludes non-live probes.
                try:
                    await self.alpha_repository.sweep_probes()
                except Exception:
                    logger.exception(
                        "Paper-probe sweep failed; retrying next scan", extra={"event": "probe_sweep_failed"}
                    )
            alpha_snapshot = await self.alpha_repository.snapshot()
            self.strategy_engine.registry.install_alphas(
                alpha_snapshot.active, alpha_snapshot.probe, bars_end_delay=self.config.market_data.bars_end_delay
            )
            if not dry_run:
                await self.alpha_repository.acknowledge(alpha_snapshot, run_id=RUN_ID)
            # A journal-only scan (the daemon's swing and intraday jobs) collects, ranks and journals; it
            # sends no card, so everything that exists to choose or decorate a card is bypassed below.
            journal_only = budget == ScanBudget.JOURNAL_ONLY
            # Only the scheduled full-universe suggestion scan may run catalog sources (PEAD drift, see
            # below). Defensive for JOURNAL_ONLY: no job sets `shadow_evidence` with it, but a catalog card
            # could not be sent anyway.
            catalog_scan = (
                not dry_run
                and budget not in (ScanBudget.NONE, ScanBudget.JOURNAL_ONLY)
                and shadow_evidence
                and not symbols
                and timeframe is None
            )
            await self.check_halt_state()
            if self.is_halted:
                logger.warning(
                    "Trading scan halted: Emergency kill switch active (%s). Skipping universe scan.",
                    self.halt_reason,
                    extra={"event": "trading_halted_scan_blocked", "reason": self.halt_reason},
                )
                if catalog_scan:
                    await self._journal_skipped_catalog(
                        alpha_snapshot, scheduled_time_et, reason=f"trading halted: {self.halt_reason}"
                    )
                return None

            scan_errors = 0
            logger.info("=== Starting Quantitative Scan ===")
            session_allowed, session_reason = await self.session_provider.is_session_active(
                instrument_type=asset_class or "all"
            )
            if not session_allowed and not bypass_session_filter:
                if not dry_run:
                    await self.readiness.observe(HealthComponent.SCAN, True, f"Session gate checked: {session_reason}")
                logger.info(
                    "Market session filter inactive (%s): %s. Skipping universe scan.",
                    asset_class,
                    session_reason,
                    extra={"event": "session_blocked", "asset_class": asset_class, "reason": session_reason},
                )
                return None

            # IDLE: an unrestricted scan that would select nothing ends before any calendar, macro or bar
            # read. The configured contracts face the selection rules below; dynamic and drift names are
            # equities, so they count only while the equity session is open. Overnight swing scans under
            # Alpaca end here. A restricted scan (named symbols or a timeframe: /scan SYMBOL, Re-evaluate,
            # the intraday job) skips the check: its selection names the reason a contract was skipped
            # ("not executable by this broker", "session closed") in the operator's reply.
            target_syms = [s.strip().upper() for s in symbols] if symbols else None
            unrestricted = not symbols and timeframe is None
            dynamic_cfg = self.config.universe.dynamic
            # DYNAMIC: only the scheduled suggestion scan (shadow_evidence) over the whole
            # universe adds screener names; manual, intraday and restricted scans never do.
            attempt_dynamic = shadow_evidence and dynamic_cfg.enabled and unrestricted
            equity_open = True
            if not dry_run and not bypass_session_filter:
                equity_open, _ = await self.session_provider.is_session_active(instrument_type="equity")
            if unrestricted:
                configured, not_executable, closed_session = self._select_contracts(
                    self.config.contracts.items(),
                    asset_class=asset_class,
                    target_syms=target_syms,
                    equity_open=equity_open,
                )
                if not configured and not (
                    equity_open and (attempt_dynamic or catalog_scan or operator_dynamic is not None)
                ):
                    idle_detail = (
                        f"Idle: nothing eligible ({len(not_executable)} not executable, "
                        f"{len(closed_session)} equity session closed)"
                    )
                    if not dry_run:
                        await self.readiness.observe(HealthComponent.SCAN, True, idle_detail)
                    logger.info(
                        "Scan idle: %s",
                        idle_detail,
                        extra={
                            "event": "scan_idle",
                            "not_executable": len(not_executable),
                            "closed_session": len(closed_session),
                        },
                    )
                    return None

            scope = {"asset_class": asset_class, "timeframe": timeframe, "restricted": bool(symbols)}
            # The whole-scan lockout: the same rule (risk.macro_lockout) the evaluator, the tap and the
            # preflight apply, from one union-calendar check.
            scan_limits = RiskLimits.from_config(self.config)
            calendar_check = await self.calendar.check(
                datetime.now(UTC), scan_limits.lockout_pre_minutes, scan_limits.lockout_post_minutes
            )
            calendar_block = calendar_check.journal_block()
            if (macro_rejection := calendar_check.lockout_rejection(scan_limits)) is not None:
                lock_event = calendar_check.lockout
                if not dry_run:
                    await self.readiness.observe(
                        HealthComponent.SCAN, True, f"Macro gate checked: {macro_rejection.reason}; entry alerts paused"
                    )
                logger.warning(
                    "Macro lockout active: %s No entry alerts will be emitted during this window.",
                    macro_rejection.reason,
                    extra={
                        "event": "macro_lockout_active",
                        "lock_event": lock_event.title if lock_event is not None else None,
                        "event_time": str(lock_event.at) if lock_event is not None else None,
                        "reason": macro_rejection.reason,
                    },
                )
                if not dry_run and unrestricted:
                    # No regime read: the journal's regime block is null for a lockout-gated scan.
                    await self._record_gated_scan(
                        decided_at=datetime.now(UTC),
                        scope=scope,
                        trigger=trigger,
                        budget=budget,
                        status=ScanStatus.MACRO_LOCKOUT,
                        gate={"rule": str(macro_rejection.rule), "reason": macro_rejection.reason},
                        gate_reason=(
                            f"macro lockout: {lock_event.title} at {lock_event.at.astimezone(UTC):%H:%M} UTC"
                            if lock_event is not None
                            else "macro calendar unverified"
                        ),
                        scheduled_time_et=scheduled_time_et,
                        calendar_block=calendar_block,
                        regime_block=None,
                        notice=None,
                    )
                if catalog_scan:
                    skip_reason = (
                        f"macro lockout: {lock_event.title}" if lock_event is not None else "macro calendar unverified"
                    )
                    await self._journal_skipped_catalog(alpha_snapshot, scheduled_time_et, reason=skip_reason)
                return None

            # REGIME (guarded): read only by a scan with something to evaluate. A read that raises (a missing
            # VIX, or any other failure, classified by type name) skips the scan visibly, never silently.
            try:
                regime = await self.regime_detector.get_regime()
            except Exception as exc:
                await self._skip_scan_for_regime(
                    exc,
                    dry_run=dry_run,
                    scope=scope,
                    trigger=trigger,
                    budget=budget,
                    scheduled_time_et=scheduled_time_et,
                    catalog_scan=catalog_scan,
                    alpha_snapshot=alpha_snapshot,
                    calendar_block=calendar_block,
                )
                return None
            logger.info("Current market volatility context: %s", regime.summary_text)
            regime_block = regime_journal_block(regime)
            current_exposure = await self.db.get_active_notional_exposure()
            active_count = await self.db.get_active_position_count()
            active_positions = await self.db.get_active_positions()
            max_positions = getattr(
                self.config.portfolio,
                "max_concurrent_positions",
                self.config.portfolio.max_concurrent_contracts,
            )
            logger.info(
                f"Portfolio Status: {active_count}/{max_positions} active positions | "
                f"Open Notional: ${current_exposure:,.2f} / ${self.config.portfolio.max_notional_exposure:,.2f} max"
            )

            started = time.monotonic()
            if include_fifteen_min is None:
                include_fifteen_min = (timeframe or "").strip().lower() == "15m" or any(
                    getattr(d, "timeframe", None) == "15m"
                    for d in (*alpha_snapshot.active, *alpha_snapshot.shadow, *alpha_snapshot.probe)
                )
            summary: dict[str, Any] = {
                # What this run covered, so the digest can aggregate suggestion scans
                # only: the 15-minute intraday job carries a timeframe, and an operator
                # or Telegram scan of named symbols is restricted.
                "scope": scope,
                "trigger": str(trigger),
                "budget": str(budget),
                "status": str(ScanStatus.COMPLETED),
                "scheduled_time_et": scheduled_time_et,
                "scanned": 0,
                "fetch_failed": [],
                "insufficient": [],
                "skipped_closed_session": [],
                "skipped_not_executable": [],
                "coverage_excluded": [],
                # Contracts with a setup skipped by the recent-duplicate rule.
                "duplicates": [],
                "candidates": 0,
                "approved": 0,
                "sent": 0,
                "runners_up": [],
            }
            scan_id = uuid4().hex
            summary["scan_id"] = scan_id

            total_candidates = 0
            total_alerts = 0
            # COLLECT: every deduplicated candidate that clears the deterministic risk
            # gate, as (candidate, evaluation, account_risk). RANK-AND-SEND follows the
            # sequential per-contract phase so the whole universe competes for the few
            # cards this session may still spend.
            approved_candidates: list[tuple[Any, Any, Any]] = []
            # The completed scan's journal funnel: contracts by gate, native setups by where they went.
            funnel = ScanFunnel()
            # contract -> the observed source of each bar frame, journaled beside the configured scan ``bars``.
            bar_feeds: dict[str, dict[str, str | None]] = {}
            # One corporate-action read per scan: the deterministic COLLECT pass and the send phase
            # judge every equity candidate against the same capture (None when the feature is off).
            corporate_lookup = await self._corporate_actions_lookup(datetime.now(UTC))
            # Likewise one filing-veto read per scan (None when the veto is off); no network in the scan path.
            filings_lookup = await self._filings_lookup(datetime.now(UTC))

            # Synthetic dynamic contracts live for this scan only: config.contracts is never mutated.
            dynamic_selection: DynamicSelection | None = None
            dynamic_assets: dict[str, AssetInfo] = {}
            dynamic_error: str | None = None
            dynamic_contracts: list[tuple[str, Any]] = []
            if attempt_dynamic:
                dynamic_selection, dynamic_assets, dynamic_error = await self._select_dynamic_universe()
            elif operator_dynamic is not None:
                # An operator's pre-validated name: the requester already ran select_dynamic.
                dynamic_selection = operator_dynamic.selection
                dynamic_assets = {operator_dynamic.asset.symbol: operator_dynamic.asset}
            if dynamic_selection is not None:
                dynamic_contracts = [
                    (entry.symbol, synthetic_contract(entry.symbol, dynamic_assets[entry.symbol].name))
                    for entry in dynamic_selection.members
                ]

            # CATALOG SOURCES (PEAD drift): only the scheduled full-universe suggestion scan at a source's
            # decision time. Event names outside the static and dynamic universes are fetched for their
            # catalog candidate only (a synthetic per-scan contract, never scanned).
            catalog_runs = [CatalogRun.begin(source, active_positions, self.config) for source in self.catalog_sources]
            catalog_only: set[str] = set()
            late_by = datetime.now(UTC) - scheduled_at if catalog_scan and scheduled_at is not None else None
            # One bound on every source's preparation together: the due sources prepare concurrently
            # under the scan lock, so a slow source cannot leave a later one less than the others have.
            due: list[CatalogRun] = []
            for run in catalog_runs:
                source = run.source
                max_lateness = timedelta(seconds=source.max_lateness_seconds(self.config))
                if late_by is not None and late_by > max_lateness:
                    # Never priced late: the decision is journaled skipped (None when this scan
                    # would not have run the source at all), with no calendar or bar reads. Lateness
                    # is measured here, after the scan-lock wait and the dynamic-universe read.
                    late_minutes = int(late_by.total_seconds() // 60)
                    late_reason = f"late decision: {late_minutes} min after {scheduled_time_et} NY"
                    run.preparation = source.skipped(
                        self.config, alpha_snapshot, scheduled_time_et, session=self._today_et(), reason=late_reason
                    )
                    if run.preparation is not None:
                        logger.warning(
                            "%s %s decision skipped, reached past the lateness cap: %s",
                            source.display_name,
                            source.card_label,
                            late_reason,
                            extra={
                                "event": f"{source.source_id}_decision_late",
                                "late_seconds": round(late_by.total_seconds(), 1),
                                "max_lateness_seconds": source.max_lateness_seconds(self.config),
                            },
                        )
                elif catalog_scan and source.applies(scheduled_time_et):
                    due.append(run)
                elif catalog_scan:
                    # The source failed to build but would have decided now: journal the unavailable
                    # decision (and its one notice) rather than go silently dead.
                    run.preparation = source.unbuilt(
                        self.config, alpha_snapshot, scheduled_time_et, session=self._today_et()
                    )
            if due:
                prepare_deadline = asyncio.get_running_loop().time() + DRIFT_PREPARE_TIMEOUT_SECONDS
                prepare_tasks = [
                    asyncio.create_task(
                        self._prepare_catalog(run.source, alpha_snapshot, active_positions, deadline=prepare_deadline)
                    )
                    for run in due
                ]
                try:
                    preparations = await asyncio.gather(*prepare_tasks)
                except BaseException:
                    # Never orphan a source: cancel the rest and let them unwind before re-raising.
                    for task in prepare_tasks:
                        task.cancel()
                    await asyncio.gather(*prepare_tasks, return_exceptions=True)
                    raise
                for run, preparation in zip(due, preparations, strict=True):
                    run.preparation = preparation
                    if not run.capped:
                        known = {c.strip("/").upper() for c in self.config.contracts} | {
                            s for s, _ in dynamic_contracts
                        }
                        source_only = {event["symbol"] for event in run.preparation.events} - known
                        catalog_only |= source_only
                        dynamic_contracts = [
                            *dynamic_contracts,
                            *((s, synthetic_contract(s, s)) for s in sorted(source_only)),
                        ]

            selected, summary["skipped_not_executable"], summary["skipped_closed_session"] = self._select_contracts(
                [*self.config.contracts.items(), *dynamic_contracts],
                asset_class=asset_class,
                target_syms=target_syms,
                equity_open=equity_open,
            )

            datasets, receipts = await self._fetch_universe(selected, include_fifteen_min=include_fifteen_min)

            # Catalog-only names never reach the coverage gate, the dynamic liquidity reference
            # or strategy scanning: the native scan sees exactly the universe it did before.
            scan_selected = [(c, i) for c, i in selected if c not in catalog_only]
            equities = {
                c
                for c, i in scan_selected
                if normalize_asset_class(str(getattr(i, "asset_class", ""))) == normalize_asset_class("equity")
            }
            try:
                if not equities:
                    # The gate only ever excludes equities against an equity reference;
                    # a futures-only selection has nothing to measure and must not warn
                    # that the (unfetched) reference is unavailable.
                    excluded, coverage_note = set[str](), None
                else:
                    excluded, coverage_note = await asyncio.to_thread(
                        coverage_exclusions,
                        datasets,
                        reference=self.config.scan.coverage_reference_symbol,
                        sessions=self.config.scan.coverage_sessions,
                        min_ratio=self.config.scan.min_bar_coverage,
                        equities=equities,
                    )
            except Exception:
                logger.exception(
                    "Coverage gate raised; skipping the gate for this scan",
                    extra={"event": "coverage_gate_error"},
                )
                excluded, coverage_note = set(), "Coverage gate skipped: gate raised an exception"
            # A failed bar read is a fetch failure, counted once by the per-contract loop: its
            # empty frame is not a coverage finding.
            excluded = {c for c in excluded if not _bars_unavailable(datasets.get(c))}
            summary["coverage_excluded"] = sorted(excluded)
            summary["coverage_note"] = coverage_note
            if coverage_note:
                logger.warning(coverage_note, extra={"event": "coverage_gate_skipped"})

            # Dynamic names that reach strategy scanning -> their screener source.
            dynamic_sources: dict[str, str] = {}
            dynamic_excluded: dict[str, str] = {}
            dynamic_reference: StaticReference | None = None
            if attempt_dynamic or operator_dynamic is not None:
                if dynamic_selection is not None:
                    dynamic_sources, dynamic_excluded, dynamic_reference = self._gate_dynamic_members(
                        dynamic_selection,
                        scan_selected,
                        {c: d for c, d in datasets.items() if c not in catalog_only},
                        excluded,
                        reference=operator_dynamic.reference if operator_dynamic is not None else None,
                    )
                summary["dynamic"] = {
                    "available": dynamic_selection is not None,
                    "error": dynamic_error,
                    "members": list(dynamic_sources),
                    "excluded": dynamic_excluded,
                    "reasons": dict(dynamic_selection.reasons) if dynamic_selection else {},
                    "raw_counts": dict(dynamic_selection.raw_counts) if dynamic_selection else {},
                    # The liquidity threshold is in the scan bars' units (IEX volume is partial).
                    "feed": self.config.market_data.bars_feed,
                    "threshold": (
                        dollar_volume_threshold(dynamic_reference, dynamic_cfg) if dynamic_reference else None
                    ),
                    "reference": {
                        "percentile": dynamic_cfg.min_dollar_volume_static_percentile,
                        "names": dynamic_reference.names if dynamic_reference else 0,
                        "value": dynamic_reference.value if dynamic_reference else None,
                        "floor": dynamic_cfg.min_median_dollar_volume,
                    },
                }
                if not dry_run and attempt_dynamic:
                    await self._journal_dynamic_universe(
                        scan_id=scan_id, selection=dynamic_selection, dynamic=summary["dynamic"], summary=summary
                    )

            funnel.selected = len(scan_selected)
            for contract, info in scan_selected:
                if contract in dynamic_excluded:
                    # Fetch failures, coverage and liquidity exclusions of dynamic names are
                    # recorded in summary["dynamic"]; they never reach strategy scanning.
                    funnel.dynamic_excluded += 1
                    continue
                data = datasets.get(contract)
                if isinstance(data, BaseException) or data is None:
                    funnel.fetch_failed += 1
                    summary["fetch_failed"].append(contract)
                    logger.warning(
                        "Fetch failed for %s: %r",
                        contract,
                        data,
                        extra={"event": "scan_fetch_failed", "contract": contract},
                    )
                    continue

                bar_feeds[contract] = {
                    "1d": _frame_attr(data, "daily", "feed"),
                    "1h": _frame_attr(data, "hourly", "feed"),
                    "15m": _frame_attr(data, "fifteen_minute", "feed"),
                }
                inst_class = getattr(info, "asset_class", AssetClass.FUTURES)
                logger.info(f"Scanning contract {contract} ({info.name} - {info.ticker}) [{inst_class}]...")
                # This contract's setups iterated and classified: the guard counts the difference as lost.
                contract_setups = contract_classified = 0
                try:
                    # Alpha shadow evidence keeps its static population: a dynamic name is
                    # selected by today's screener, not by any alpha's declared universe.
                    if not dry_run and contract not in dynamic_sources:
                        observed_as_of = receipts.get(contract)
                        if (bars_delay := self.config.market_data.bars_end_delay) is not None:
                            # Delayed scan bars hold nothing after receipt - delay: a bar closing later is
                            # partial, so it must not count as complete (nor its forecast as fresh).
                            observed_as_of = (observed_as_of or datetime.now(UTC)) - bars_delay
                        await self.alpha_shadow.observe(alpha_snapshot, data, as_of=observed_as_of)

                    # The hourly frame, not the 4h one: resampling an empty frame drops its attrs.
                    if _bars_unavailable(data):
                        funnel.fetch_failed += 1
                        summary["fetch_failed"].append(contract)
                        logger.warning(
                            "Bars unavailable for %s; counted as fetch_failed",
                            contract,
                            extra={"event": "scan_bars_unavailable", "contract": contract},
                        )
                        continue

                    if data.daily.empty or data.four_hour.empty:
                        funnel.insufficient += 1
                        summary["insufficient"].append(contract)
                        logger.warning(f"Insufficient data for {contract}, skipping.")
                        continue

                    if contract in excluded:
                        logger.info(
                            "Coverage gate excluded %s from strategy scanning",
                            contract,
                            extra={"event": "coverage_excluded", "contract": contract},
                        )
                        funnel.coverage_excluded += 1
                        continue

                    funnel.scanned += 1
                    summary["scanned"] += 1

                    candidates = await asyncio.to_thread(
                        self.strategy_engine.scan_contract,
                        data,
                        asset_class=inst_class,
                        override_strategy=strategy,
                        override_mode=strategy_mode,
                        timeframe=timeframe,
                        # Registry alphas never evaluate a dynamic name: native strategies only.
                        native_only=contract in dynamic_sources,
                    )
                    if timeframe:
                        tf_norm = timeframe.strip().lower()
                        candidates = [c for c in candidates if getattr(c, "timeframe", "").lower() == tf_norm]

                    for candidate in candidates:
                        total_candidates += 1
                        contract_setups += 1
                        funnel.raw_setups += 1
                        funnel.raw_setups_by_strategy[candidate.strategy] += 1
                        logger.info(
                            "Found setup: %s %s via %s at %.2f",
                            candidate.contract,
                            candidate.direction,
                            candidate.strategy,
                            candidate.current_price,
                            extra={
                                "event": "candidate_found",
                                "contract": candidate.contract,
                                "direction": candidate.direction,
                                "strategy": candidate.strategy,
                                "price": candidate.current_price,
                            },
                        )

                        admitted, refusal = await self._admit_candidate(
                            candidate,
                            dedup_exempt_setups=dedup_exempt_setups,
                            current_exposure=current_exposure,
                            active_positions=active_positions,
                            dry_run=dry_run,
                            corporate_actions=corporate_lookup,
                            filings=filings_lookup,
                        )
                        contract_classified += 1
                        if refusal is not None:
                            funnel.record_refusal(refusal)
                            if refusal.kind is RefusalKind.DUPLICATE:
                                if candidate.contract not in summary["duplicates"]:
                                    summary["duplicates"].append(candidate.contract)
                            elif refusal.kind is RefusalKind.ACCOUNT_RISK_UNAVAILABLE:
                                scan_errors += 1
                        elif admitted is not None:
                            approved_candidates.append(admitted)

                except Exception as exc:
                    scan_errors += 1
                    funnel.errors[type(exc).__name__] += 1
                    funnel.setups_lost_to_errors += contract_setups - contract_classified
                    logger.exception(f"Error scanning {contract}")

            # CATALOG COLLECT: each source's prepared events, already in its own order (PEAD: the study's
            # reaction z descending, then symbol), through the same dedup/account-risk/deterministic
            # gates as native candidates. They never enter the setup_quality ranking.
            for run in catalog_runs:
                prep = run.preparation
                if prep is None or prep.status != "ok":
                    continue
                for event in prep.events:
                    symbol = event["symbol"]
                    if run.capped:
                        run.outcomes[symbol] = run.cap_reason
                        continue
                    try:
                        cand = run.source.candidate(event, datasets.get(symbol), prep)
                        if isinstance(cand, str):
                            run.outcomes[symbol] = cand
                            continue
                        admitted, refusal = await self._admit_candidate(
                            cand,
                            dedup_exempt_setups=dedup_exempt_setups,
                            current_exposure=current_exposure,
                            active_positions=active_positions,
                            dry_run=dry_run,
                            corporate_actions=corporate_lookup,
                            filings=filings_lookup,
                        )
                        if refusal is not None:
                            # The catalog decision journals the refusal's text; the funnel counts natives only.
                            run.outcomes[symbol] = str(refusal)
                            if refusal.kind is RefusalKind.ACCOUNT_RISK_UNAVAILABLE:
                                scan_errors += 1
                        elif admitted is not None:
                            run.ranked.append(admitted)
                    except Exception as exc:
                        scan_errors += 1
                        run.outcomes[symbol] = f"error: {type(exc).__name__}"
                        logger.exception(
                            "%s %s candidate failed for %s",
                            run.source.display_name,
                            run.source.card_label,
                            symbol,
                            extra={"event": f"{run.source.source_id}_candidate_failed", "contract": symbol},
                        )

            # RANK AND SEND: best setup first, ties broken deterministically so a rerun
            # of the same universe spends the budget on the same names.
            ranked = sorted(
                approved_candidates,
                key=lambda item: (-self._setup_quality(item[0]), item[0].contract, item[0].strategy),
            )
            native_count = len(ranked)
            funnel.admitted = native_count
            # Deterministic approvals eligible for ranking, not cards sent: the budget,
            # the send-phase evaluation and send failures all thin this number down.
            summary["approved"] = native_count
            # SHADOW: evidence only. It reads `ranked` and never reorders, filters or
            # gates it; a failure leaves every block None and the scan unchanged.
            # `shadow_evidence` is an explicit keyword the caller must opt into -- only
            # `make_suggestion_scan`'s scheduled job passes True -- never inferred from
            # scan shape: the daemon's 4-hourly swing scan and an unrestricted operator
            # or Telegram scan share this scan's shape (no symbols, no timeframe) but
            # never request shadow evidence. The full-universe restriction below is a
            # second, defensive check: even a caller that mistakenly asks for shadow
            # evidence on a symbol- or timeframe-scoped scan gets no scoring, since only
            # the unrestricted population matches the setup study's own. The ranked
            # journal further below is independent of this flag.
            decided_at = datetime.now(UTC)
            compute_shadow_evidence = shadow_evidence and not symbols and timeframe is None and not journal_only
            shadow_by_rank: list[dict[str, Any] | None] = [None] * len(ranked)
            if not dry_run and ranked and compute_shadow_evidence:
                shadow_by_rank = await self._shadow_blocks(ranked, datasets, decided_at, summary)
            # Catalog candidates follow the whole native ranking, source by source, each in its own (event)
            # order; they have no shadow block and are never journaled as ranked candidates.
            # `catalog_by_rank` names each rank's source run (None for a native rank).
            catalog_by_rank: list[CatalogRun | None] = [None] * native_count
            for run in catalog_runs:
                run.start = len(ranked)
                ranked = [*ranked, *run.ranked]
                catalog_by_rank.extend([run] * len(run.ranked))
            shadow_by_rank = [*shadow_by_rank, *([None] * (len(ranked) - native_count))]
            # A journal-only scan sends nothing: every native candidate (no drift candidate exists) is journaled
            # as such, and the send loop below has nothing to send.
            outcomes: list[str | None] = [RankedOutcome.JOURNAL_ONLY if journal_only else None] * len(ranked)
            llm_by_rank: list[dict[str, Any] | None] = [None] * len(ranked)
            signal_ids_by_rank: list[int | None] = [None] * len(ranked)
            # BROAD-INDEX EXCLUSION (a card-selection rule, not an entry-risk rule): an unrestricted scan
            # sends no native card on a broad US equity index ETF. The 1-based ranks excluded here are
            # refused first in the send loop and dropped from news and book sizing, which would otherwise
            # spend fetches and the news scoring budget on a name that cannot be carded. A restricted scan
            # (`/scan SPY`), a drift card and a policy-locked card (alpha, probe, catalog) are unaffected, and
            # a journal-only scan keeps every native candidate `journal_only` (its send loop never runs).
            broad_index: frozenset[str] = (
                frozenset()
                if symbols or journal_only
                else frozenset(normalize_symbol(symbol) for symbol in self.config.scan.broad_index_etfs)
            )
            broad_excluded = frozenset(
                rank
                for rank, (c, _, _) in enumerate(ranked[:native_count], 1)
                if normalize_symbol(c.contract) in broad_index and not self._policy_locked(c, probe=True)
            )
            # BOOK SIZING (L3): one covariance/book build per scan, from the scan's own daily bars plus
            # at most one bounded fetch for book names outside it. A dry run's simulated book is empty,
            # so it never prepares (and never fetches); `prepare` itself never raises.
            # Only equity candidates are sized; a scan with none (the intraday futures scan) skips it.
            equity_class = normalize_asset_class(AssetClass.EQUITY)
            book_candidates = [
                c.contract
                for rank, (c, _, _) in enumerate(ranked[:native_count], 1)
                if rank not in broad_excluded
                and normalize_asset_class(str(getattr(c, "asset_class", ""))) == equity_class
            ]
            book_context = (
                None
                if dry_run or journal_only or not book_candidates
                else await self.book_sizer.prepare(
                    active_positions,
                    datasets,
                    as_of=self.session_start_et(decided_at).date(),
                    candidates=book_candidates,
                )
            )
            book_by_rank: list[BookSizingDecision | None] = [None] * len(ranked)
            # EVIDENCE: one snapshot read per scan; every native card states its own (strategy,
            # timeframe, direction) record. Catalog cards (PEAD drift, insider watch) carry none, so card_policy never
            # judges them. A journal-only scan reads no snapshot and states no evidence, so the card policy
            # below has nothing to judge.
            card_policy = self.config.card_policy
            snapshot = None if journal_only else await self._card_stats_snapshot(summary)
            evidence_by_rank: list[CardEvidence | None] = [
                None
                if journal_only or catalog_by_rank[index] is not None
                else lookup(
                    snapshot,
                    candidate.strategy,
                    candidate.timeframe,
                    candidate.direction,
                    now=decided_at,
                    max_age=timedelta(seconds=card_policy.stats_max_age_seconds),
                    min_mature=card_policy.min_mature_cards,
                )
                for index, (candidate, _det_res, _account_risk) in enumerate(ranked)
            ]
            # A policy-locked card (versioned alpha or paper probe) shows its evidence but is outside
            # the send policy: no decision, so no withhold and an all-null `card_policy` block.
            policy_by_rank: list[CardPolicyDecision | None] = [
                decide(card_policy, evidence)
                if evidence is not None and not self._policy_locked(candidate, probe=True)
                else None
                for (candidate, _det_res, _account_risk), evidence in zip(ranked, evidence_by_rank, strict=True)
            ]
            # NEWS CONTEXT: one fetch per scan without a timeframe, before the send loop, for every ranked
            # native equity candidate and every catalog candidate whose source carries news (an insider watch
            # card; a PEAD probe carries none). The intraday job (it passes a timeframe) never fetches or
            # scores news; a scan without the LLM keeps counts and headlines and scores nothing. A
            # journal-only scan sends no card for news to decorate, so it fetches and scores nothing.
            no_news = broad_excluded | frozenset(
                rank for rank, run in enumerate(catalog_by_rank, 1) if run is not None and not run.source.news_context
            )
            news_by_rank: list[dict[str, Any] | None] = (
                await self._news_blocks(ranked, use_llm=use_llm, excluded_ranks=no_news)
                if timeframe is None and not journal_only
                else [None] * len(ranked)
            )
            cfg = self.config.scan
            groups_used: dict[str, int] = {}
            if journal_only:
                # No budget read: a journal-only scan spends no card, so there is nothing to derive from
                # today's signals. All-zero allowances also refuse every send, were the loop below ever reached.
                remaining_scan = remaining_session = 0
            elif budget == ScanBudget.NONE:
                remaining_scan = remaining_session = len(ranked)
                # Catalog sources never run without a budget: each run's allowance stays 0.
                if operator_dynamic is not None and not dry_run:
                    # An operator-requested dynamic name shares the one-dynamic-card-per-session
                    # cap: only the dynamic group is counted and enforced (see capped_groups).
                    today = await self.db.signals_since(self.session_start_et())
                    groups_used[DYNAMIC_CORRELATION_GROUP] = sum(1 for row in today if self._counts_as_dynamic(row))
            else:
                # Durable, derived budget: a restart mid-session must not hand out a
                # fresh allowance, so today's spend is read back from recorded signals.
                today = await self.db.signals_since(self.session_start_et())
                # Each catalog source spends its own derived budget, outside the native one; the
                # correlation-group caps below still count every card recorded today.
                catalog_ids = self._catalog_strategy_ids()
                native_today = [row for row in today if row["strategy"] not in catalog_ids]
                remaining_session = max(0, cfg.max_cards_per_session - len(native_today))
                for run in catalog_runs:
                    run.remaining = max(
                        0,
                        run.source.max_cards_per_session(self.config)
                        - sum(1 for row in today if row["strategy"] == run.source.strategy_id),
                    )
                remaining_scan = cfg.max_cards_per_scan if budget == ScanBudget.FULL else len(ranked)
                for row in today:
                    for group in self._scan_groups(row["contract"], dynamic=self._counts_as_dynamic(row)):
                        groups_used[group] = groups_used.get(group, 0) + 1
            llm_budget = cfg.max_llm_evaluations_per_scan
            # LLM CIRCUIT BREAKER (this scan only; the next scan starts closed): after the first gate error, native
            # or catalog, every later candidate that would call the gate gets the error result without a call
            # (``LLMUnavailableEarlierInScan``), so an outage costs one ``llm_gate.timeout_seconds``. A skipped
            # evaluation spends the LLM budget as a call would: the candidates it withholds are exactly those a
            # working gate would have evaluated. A scheduled suggestion scan that opens it queues the New York date's
            # one outage notice with its journal event (``llm_gate_unavailable_notice``); no other scan does.
            llm_breaker: str | None = None
            llm_notice: ScanNotice | None = None

            def card_groups(contract: str, *, drift: bool) -> set[str]:
                """Groups a card on this contract counts toward. A catalog (``drift``) card is
                never a dynamic name (its event calendar chose it, not the screener), but its
                configured sector groups still apply."""
                if drift:
                    return self.correlation_groups_of(contract)
                return self._scan_groups(contract, dynamic=contract in dynamic_sources)

            def capped_groups(contract: str, *, drift: bool = False) -> set[str]:
                """Groups whose per-session card cap this candidate must respect."""
                if budget != ScanBudget.NONE:
                    return card_groups(contract, drift=drift)
                # NONE skips the group cap, except for an operator-requested dynamic name.
                dynamic = contract in dynamic_sources and not drift
                return {DYNAMIC_CORRELATION_GROUP} if operator_dynamic is not None and dynamic else set()

            # One session-clock read per (contract, extended validity) that actually records a card.
            session_closes: dict[tuple[str, bool], str | None] = {}
            # Contracts carded by this scan so far (``normalize_symbol``, admission's same-symbol notion): a watch
            # event never cards a symbol a native or PEAD card of the same scan already did (they send first).
            carded_contracts: set[str] = set()
            # SEND: a journal-only scan has no send phase (no LLM, no `record_signal`, no outbox); its
            # outcomes were set to `journal_only` above, so the loop is given nothing to send.
            for rank, (candidate, _det_res, account_risk) in enumerate([] if journal_only else ranked, 1):
                # One failed send must not abandon the rest of the ranking or the scan's
                # own bookkeeping, exactly as the per-contract guard protects COLLECT.
                catalog = catalog_by_rank[rank - 1]
                is_catalog = catalog is not None
                try:
                    reason = None
                    fixed_outcome: str | None = None
                    if rank in broad_excluded:
                        # First, so the outcome never depends on how much budget is left.
                        reason, fixed_outcome = BROAD_INDEX_REASON, RankedOutcome.BROAD_INDEX_EXCLUDED
                    elif (
                        catalog is not None
                        and catalog.source.kind == "watch"
                        and normalize_symbol(candidate.contract) in carded_contracts
                    ):
                        reason = CARDED_THIS_SCAN
                    elif catalog is not None and catalog.remaining <= 0:
                        reason = catalog.source.budget_spent_reason
                    elif not is_catalog and remaining_scan <= 0:
                        reason = "per-scan budget spent"
                    elif not is_catalog and remaining_session <= 0:
                        reason = "per-session budget spent"
                    elif any(
                        groups_used.get(g, 0) >= cfg.max_cards_per_group_per_session
                        for g in capped_groups(candidate.contract, drift=is_catalog)
                    ):
                        reason = "correlation group already has a card this session"
                    elif use_llm and not is_catalog and llm_budget <= 0:
                        # Only an LLM scan spends this budget; a deterministic scan is
                        # bounded by the card budget alone. A drift candidate's LLM pass is
                        # commentary only and never spends it.
                        reason = "LLM evaluation budget spent"
                    elif (
                        not is_catalog
                        and self._extends_validity(candidate, drift=False)
                        and await self.db.live_signal_id(candidate.contract, strategy=candidate.strategy) is not None
                    ):
                        # A carried card outlives the duplicate window: one live card per setup.
                        reason = LIVE_CARD_PENDING
                    # CARD POLICY (native only, after the budget refusals, before the LLM): a switch on
                    # measured evidence. Enforce withholds and falls through to the next rank like a
                    # veto, spending no card or LLM budget; preview logs and sends.
                    decision = policy_by_rank[rank - 1]
                    if reason is None and decision is not None and decision.would_withhold:
                        if decision.withhold:
                            reason, fixed_outcome = decision.reason, RankedOutcome.CARD_POLICY_WITHHELD
                        else:
                            logger.info(
                                "Card policy preview: would withhold %s %s (%s)",
                                candidate.contract,
                                candidate.strategy,
                                decision.reason,
                                extra={
                                    "event": "card_policy_would_withhold",
                                    "contract": candidate.contract,
                                    "strategy": candidate.strategy,
                                    "direction": candidate.direction,
                                    "measured_ev": decision.measured_ev,
                                    "n_mature": decision.n_mature,
                                    "rank": rank,
                                },
                            )
                    if reason:
                        outcomes[rank - 1] = fixed_outcome or reason
                        summary["runners_up"].append(self._runner_up(candidate, reason))
                        continue

                    if use_llm and not is_catalog:
                        llm_budget -= 1
                    eval_res = await self.evaluator.evaluate_candidate(
                        candidate,
                        current_open_notional=current_exposure,
                        use_llm=use_llm,
                        active_positions=active_positions,
                        current_drawdown_pct=float(account_risk.drawdown_pct) if account_risk else 0.0,
                        current_equity=float(account_risk.equity) if account_risk else None,
                        corporate_actions=corporate_lookup,
                        filings=filings_lookup,
                        news_context=news_by_rank[rank - 1],
                        skip_llm_reason=llm_breaker,
                    )

                    verdict = llm_by_rank[rank - 1] = self._llm_block(eval_res)
                    # Keyed on the presence of an error, never on its type name (a deadline is named by
                    # whichever timer fires first).
                    llm_error = verdict["error"] if verdict is not None else None
                    if llm_error is not None and llm_breaker is None:
                        llm_breaker = LLM_UNAVAILABLE_EARLIER_IN_SCAN
                        logger.warning(
                            "LLM gate unavailable (%s); no further LLM calls in this scan",
                            llm_error,
                            extra={
                                "event": "llm_gate_breaker_open",
                                "contract": candidate.contract,
                                "error_type": llm_error,
                                "rank": rank,
                            },
                        )
                        if trigger == ScanTrigger.SUGGESTION_SCAN and not dry_run:
                            llm_notice = llm_gate_unavailable_notice(
                                llm_error, at=datetime.now(UTC), scheduled_time_et=scheduled_time_et
                            )
                    runner_reason: str | None = None
                    if llm_error is not None and verdict is not None and verdict["applied"]:
                        # Fail closed on the verdict itself, whatever the evaluation's own approval says: a native
                        # card the gate could not evaluate is withheld, with no signal and no notification (so
                        # never auto-entered). A catalog card on error is commentary, sent below with its label.
                        outcomes[rank - 1] = RankedOutcome.LLM_UNAVAILABLE
                        runner_reason = llm_unavailable_reason(llm_error)
                    elif not eval_res.approved:
                        if verdict is not None and verdict["applied"] and not verdict["approved"]:
                            outcomes[rank - 1] = RankedOutcome.LLM_VETOED
                            runner_reason = f"LLM vetoed: {eval_res.rejection_reason}"
                        else:
                            outcomes[rank - 1] = runner_reason = f"rejected: {eval_res.rejection_reason}"
                    if runner_reason is not None:
                        summary["runners_up"].append(self._runner_up(candidate, runner_reason))
                        logger.info(
                            "Candidate rejected by risk engine: %s",
                            eval_res.rejection_reason or runner_reason,
                            extra={
                                "event": "candidate_rejected",
                                "phase": "send",
                                "contract": candidate.contract,
                                "rejection_reason": eval_res.rejection_reason,
                                "rejection_rule": eval_res.rejection_rule,
                            },
                        )
                        continue

                    # BOOK SIZING (native cards; drift and policy-locked cards are exempt inside `decide`).
                    # It runs after the LLM, so a blocked card has spent LLM budget but, like a veto, no
                    # scan or session card budget: those are charged only once a card is recorded.
                    book_decision: BookSizingDecision | None = None
                    if not is_catalog:
                        # The smaller of configured cash and observed equity, as the per-trade budget uses.
                        try:
                            risk_capital_now = risk_capital(
                                RiskLimits.from_config(self.config).cash,
                                float(account_risk.equity) if account_risk else None,
                            )
                        except ValueError:
                            risk_capital_now = math.nan  # `decide` reports it as unavailable
                        book_decision, sized = self.book_sizer.decide(
                            book_context,
                            candidate=candidate,
                            eval_res=eval_res,
                            risk_capital=risk_capital_now,
                            dry_run=dry_run,
                        )
                        book_decision = await self.book_sizer.attach_shadow(book_context, book_decision)
                        book_by_rank[rank - 1] = book_decision
                        if sized is None:
                            outcomes[rank - 1] = RankedOutcome.BOOK_SIZING_BLOCKED
                            summary["runners_up"].append(
                                self._runner_up(candidate, book_decision.reason or "book sizing")
                            )
                            continue
                        eval_res = sized
                    book_block = book_decision.model_dump(mode="json") if book_decision is not None else None

                    evidence = evidence_by_rank[rank - 1]
                    card_evidence = evidence.model_dump(mode="json") if evidence is not None else None
                    evidence_keys: dict[str, Any] = (
                        {"card_evidence": card_evidence, "card_policy": journal_block(decision, card_policy.mode)}
                        if card_evidence is not None
                        else {}
                    )
                    if dry_run:
                        logger.info("[DRY RUN] Approved signal would be emitted:")
                        print(
                            format_terminal_card(
                                eval_res,
                                candidate.strategy,
                                self.config.portfolio.cash,
                                regime_summary=regime.summary_text,
                                card_evidence=card_evidence,
                            )
                        )
                        continue

                    extend = self._extends_validity(candidate, drift=is_catalog)
                    if (candidate.contract, extend) not in session_closes:
                        session_closes[(candidate.contract, extend)] = await self._card_valid_until(
                            candidate.contract, extend=extend
                        )
                    valid_until = session_closes[(candidate.contract, extend)]
                    validity = {"valid_until": valid_until} if valid_until else {}
                    # Only a plain native card the broker can execute is session-bounded: alpha and
                    # catalog cards (drift, insider watch, probes) are policy-locked and carry their own
                    # `alpha_policy.lifetime`; a futures card under alpaca is never submitted.
                    lifetime_marker = (
                        None
                        if is_catalog or candidate.alpha_policy or candidate.alpha_version
                        else native_entry_lifetime_marker(self.config, str(eval_res.asset_class))
                    )
                    lifetime = {NATIVE_ENTRY_LIFETIME_KEY: lifetime_marker} if lifetime_marker else {}
                    # Paper auto-entry (item 1.4): a native, lifetime-marked card of a scheduled suggestion scan
                    # that the LLM gate approved is entered by the sweep (`auto_enter_pending`) instead of waiting
                    # for a tap. A card no LLM approved (a `--no-llm` scan's) stays an ordinary tap card.
                    # A catalog source listed in `execution.auto_entry_catalog` (PEAD probe, insider watch) is
                    # entered too, without an LLM approval, but only when its policy's lifetime resolves through
                    # the one resolver: a card whose lifetime cannot be resolved stays a tap card. A catalog
                    # card carries the policy (and the PEAD probe a version) of its source, so only a non-catalog
                    # card with one is a registry alpha.
                    catalog_source = catalog.source.source_id if catalog is not None else None
                    if catalog_source is not None and not self._catalog_lifetime_resolves(candidate.alpha_policy):
                        logger.warning(
                            "Catalog card %s has no resolvable entry lifetime; it stays a tap card",
                            catalog_source,
                            extra={"event": "catalog_auto_entry_lifetime_unresolved", "source": catalog_source},
                        )
                        catalog_source = None
                    auto_marker = auto_entry_marker(
                        self.config,
                        trigger=trigger,
                        is_catalog=is_catalog,
                        alpha=not is_catalog and bool(candidate.alpha_policy or candidate.alpha_version),
                        lifetime_marker=lifetime_marker,
                        llm_verdict=llm_by_rank[rank - 1],
                        catalog_source=catalog_source,
                    )

                    # Record to database
                    sig_id = await self.db.record_signal(
                        timeframe=candidate.timeframe,
                        alpha_version=candidate.alpha_version,
                        alpha_policy=candidate.alpha_policy,
                        decision_provenance={
                            "candle_timestamp": candidate.candle_timestamp,
                            "alpha_score": candidate.alpha_score,
                            "contributors": candidate.contributors,
                            "account_risk_fingerprint": account_risk.fingerprint if account_risk else None,
                            PAPER_PROBE_TAG: candidate.probe,
                            "setup_quality": self._setup_quality(candidate),
                            # A catalog card's rank is its place among this scan's candidates from its source.
                            "rank": rank - catalog.start if catalog is not None else rank,
                            "candidates_considered": len(catalog.ranked) if catalog is not None else native_count,
                            "budget": str(budget),
                            "shadow_ranker": shadow_by_rank[rank - 1],
                            "llm_verdict": llm_by_rank[rank - 1],
                            "book_sizing": book_block,
                            "corporate_actions": eval_res.corporate_actions,
                            "filings": eval_res.filings,
                            "news": self._news_block(eval_res),
                            "regime": regime_block,
                            **evidence_keys,
                            # A catalog card is never tagged dynamic; catalog admission requires
                            # its same-session event naming the contract.
                            **(
                                {
                                    catalog.source.provenance_key: candidate.catalog_event,
                                    **catalog.source.card_provenance(candidate, catalog.preparation),
                                }
                                if catalog is not None
                                else self._dynamic_tag(candidate.contract, dynamic_sources)
                            ),
                            # A watch card never earns promotion credit; the auto-entry marker decides tap-only vs auto (auto_entry_catalog).
                            **(
                                {"card_kind": "watch"} if catalog is not None and catalog.source.kind == "watch" else {}
                            ),
                            **validity,
                            **lifetime,
                            **({AUTO_ENTRY_KEY: auto_marker} if auto_marker else {}),
                        },
                        contract=eval_res.contract,
                        strategy=candidate.strategy,
                        direction=eval_res.direction,
                        entry_price=eval_res.entry_price,
                        stop_loss=eval_res.stop_loss,
                        take_profit=eval_res.take_profit,
                        risk_dollars=eval_res.risk_dollars,
                        reward_dollars=eval_res.reward_dollars,
                        notional_value=eval_res.notional_value,
                        status=SignalStatus.PENDING,
                        raw_response=eval_res.model_dump_json(),
                        asset_class=str(eval_res.asset_class),
                        quantity=eval_res.quantity,
                        notification={
                            "eval_res": eval_res.model_dump(mode="json"),
                            "strategy": candidate.strategy,
                            "regime_summary": regime.summary_text,
                            "probe_risk_cap": self.config.alpha_pipeline.probe_risk_dollars
                            if candidate.probe
                            else None,
                            # The source fact marks only a "card_facts" card (insider watch); a PEAD ("drift") card
                            # renders the generic auto-entry line and carries no source fact.
                            **(
                                {
                                    catalog.source.notification_key: {**facts, AUTO_ENTRY_SOURCE_FACT: True}
                                    if auto_marker and catalog.source.notification_key == "card_facts"
                                    else facts
                                }
                                if catalog is not None
                                and (facts := catalog.source.card_facts(candidate, catalog.preparation)) is not None
                                else {}
                            ),
                            **({"card_evidence": card_evidence} if card_evidence is not None else {}),
                            "book_sizing": book_block,
                            **({"entry_session_bound": True} if lifetime else {}),
                            **({"auto_entry": "placing"} if auto_marker else {}),
                            **validity,
                        },
                    )

                    # The card exists from here on, so charge the budget before any
                    # further bookkeeping: an exception later in this iteration must
                    # never leave a recorded card uncharged.
                    total_alerts += 1
                    outcomes[rank - 1] = RankedOutcome.SENT
                    signal_ids_by_rank[rank - 1] = sig_id
                    carded_contracts.add(normalize_symbol(candidate.contract))
                    if catalog is not None:
                        catalog.remaining -= 1
                    else:
                        remaining_scan -= 1
                        remaining_session -= 1
                    for group in card_groups(candidate.contract, drift=is_catalog):
                        groups_used[group] = groups_used.get(group, 0) + 1

                    logger.info(
                        "Signal #%d approved and recorded: %s %s via %s (risk: $%.2f, notional: $%.2f)",
                        sig_id,
                        eval_res.contract,
                        eval_res.direction,
                        candidate.strategy,
                        eval_res.risk_dollars,
                        eval_res.notional_value,
                        extra={
                            "event": "signal_approved",
                            "signal_id": sig_id,
                            "contract": eval_res.contract,
                            "direction": eval_res.direction,
                            "strategy": candidate.strategy,
                            "risk_dollars": eval_res.risk_dollars,
                            "notional_value": eval_res.notional_value,
                            "quantity": eval_res.quantity,
                            "entry_price": eval_res.entry_price,
                            "setup_quality": self._setup_quality(candidate),
                            "rank": rank,
                        },
                    )

                    # This card joins the scan's book: later candidates' sizing sees its notional,
                    # and the shared book rules (agentic_trader.risk.book_gates) see its notional
                    # and planned stop risk.
                    current_exposure += eval_res.notional_value
                    active_positions.append(
                        {
                            "contract": eval_res.contract,
                            "symbol": eval_res.contract,
                            "direction": eval_res.direction,
                            "asset_class": str(eval_res.asset_class),
                            "notional_value": eval_res.notional_value,
                            "risk_dollars": eval_res.risk_dollars,
                        }
                    )
                    if book_context is not None and not is_catalog:
                        book_context = book_context.with_card(
                            symbol=eval_res.contract,
                            direction=eval_res.direction,
                            notional=eval_res.notional_value,
                            asset_class=eval_res.asset_class,
                        )

                except Exception as exc:
                    scan_errors += 1
                    if outcomes[rank - 1] is None:
                        outcomes[rank - 1] = f"error: {type(exc).__name__}"
                    logger.exception(f"Error scanning {candidate.contract}")
                    continue

            # Every eligible scan journals once, a zero-candidate one included (the idle check above
            # already ended a scan with nothing to select). The LLM outage notice rides in the same transaction.
            if not dry_run and budget != ScanBudget.NONE and not symbols and timeframe is None:
                await self._journal_scan_ranking(
                    scan_id=scan_id,
                    decided_at=decided_at,
                    budget=budget,
                    trigger=trigger,
                    status=ScanStatus.COMPLETED,
                    gate=None,
                    scheduled_time_et=scheduled_time_et,
                    calendar_block=calendar_block,
                    regime_block=regime_block,
                    funnel=funnel.journal_block(),
                    bar_feeds=bar_feeds,
                    notice=llm_notice,
                    ranked=ranked[:native_count],
                    outcomes=outcomes[:native_count],
                    shadow_by_rank=shadow_by_rank[:native_count],
                    llm_by_rank=llm_by_rank[:native_count],
                    news_by_rank=news_by_rank[:native_count],
                    filings_lookup=filings_lookup,
                    signal_ids_by_rank=signal_ids_by_rank[:native_count],
                    card_policy_by_rank=policy_by_rank[:native_count],
                    book_by_rank=book_by_rank[:native_count],
                    snapshot_key=snapshot.snapshot_key if snapshot is not None else None,
                    dynamic_sources=dynamic_sources,
                    summary=summary,
                )
            elif llm_notice is not None:
                # Outside the journal contract (a suggestion scan always journals), the notice still goes out once.
                try:
                    await append_scan_journal(
                        self.db,
                        et_date=self.session_start_et(decided_at).date().isoformat(),
                        scan_id=scan_id,
                        payload=None,
                        notice=llm_notice,
                    )
                except Exception as exc:
                    self._scan_journal_failed(summary, exc)

            for run in catalog_runs:
                prep = run.preparation
                if prep is None:
                    continue
                for index, (cand, _det, _risk) in enumerate(run.ranked, start=run.start):
                    run.outcomes[cand.contract] = outcomes[index] or "not sent"
                summary[run.source.summary_key] = {
                    "status": prep.status,
                    "reason": prep.reason,
                    "events": len(prep.events),
                    "sent": sum(1 for outcome in run.outcomes.values() if outcome == "sent"),
                }
                await self._journal_catalog(
                    run.source,
                    CatalogDecision(scan_id, prep, run.outcomes, run.open_positions),
                    summary=summary,
                )

            summary["candidates"] = total_candidates
            summary["sent"] = total_alerts
            # The digest's LLM lines: native candidates the gate vetoed, and those it could not evaluate.
            summary["llm_vetoed"] = sum(1 for outcome in outcomes if outcome == RankedOutcome.LLM_VETOED)
            summary["llm_unavailable"] = sum(1 for outcome in outcomes if outcome == RankedOutcome.LLM_UNAVAILABLE)
            summary["duration_seconds"] = round(time.monotonic() - started, 3)
            self._record_scan_summary(summary)
            self.metrics.observe_histogram(
                "trader_scan_duration_seconds",
                summary["duration_seconds"],
                help_text="Wall-clock duration of one universe scan",
            )
            logger.info(
                "=== Scan Complete: %d candidates evaluated, %d alerts emitted ===",
                summary["candidates"],
                summary["sent"],
                extra={
                    "event": "scan_completed",
                    **{k: (len(v) if isinstance(v, list) else v) for k, v in summary.items()},
                },
            )
            # Fetch failures are scan errors too: a scan where every name failed to fetch
            # must not report SCAN readiness as healthy. Insufficient data (an empty
            # frame that was fetched successfully) is not an error on its own -- a wide
            # universe legitimately contains thin names -- so it is surfaced in the
            # detail string only, not counted toward scan_errors.
            n_fetch_failed = len(summary["fetch_failed"])
            n_insufficient = len(summary["insufficient"])
            scan_errors += n_fetch_failed
            # A selection that reached strategy scanning for nothing at all is a silent
            # whole-scan failure even when every individual name looked merely thin.
            scanned_nothing = bool(scan_selected) and summary["scanned"] == 0
            if not dry_run:
                if scanned_nothing:
                    detail = (
                        f"0 of {len(scan_selected)} instruments scanned ({n_fetch_failed} fetch failed, "
                        f"{n_insufficient} insufficient, {len(summary['coverage_excluded'])} coverage excluded)"
                    )
                else:
                    detail = (
                        f"{scan_errors} instrument errors ({n_fetch_failed} fetch failed, "
                        f"{n_insufficient} insufficient)"
                    )
                await self.readiness.observe(HealthComponent.SCAN, scan_errors == 0 and not scanned_nothing, detail)
            # Monitor any active positions for stop loss or take profit crossings
            if not dry_run:
                await self.monitor_positions()
            return summary

    def _select_contracts(
        self,
        items: Iterable[tuple[str, Any]],
        *,
        asset_class: str,
        target_syms: list[str] | None,
        equity_open: bool,
    ) -> tuple[list[tuple[str, Any]], list[str], list[str]]:
        """The contracts a scan fetches, then those skipped as not executable and for a closed equity session.

        One rule for the idle check (the configured contracts) and the selection (plus dynamic and
        drift names): the symbol restriction and asset-class filter drop a contract silently.
        """
        selected: list[tuple[str, Any]] = []
        not_executable: list[str] = []
        closed_session: list[str] = []
        for contract, info in items:
            clean_contract = contract.strip("/").upper()
            if target_syms and (contract.upper() not in target_syms and clean_contract not in target_syms):
                continue

            inst_class = getattr(info, "asset_class", AssetClass.FUTURES)
            inst_class_norm = normalize_asset_class(str(inst_class))
            req_class_norm = normalize_asset_class(asset_class)
            if asset_class and asset_class.lower() != "all" and inst_class_norm != req_class_norm:
                continue
            if not executes_asset_class(self.config.execution_mode, inst_class_norm):
                # A card the broker's entry admission would refuse cannot be accepted.
                not_executable.append(contract)
                continue
            if inst_class_norm == normalize_asset_class("equity") and not equity_open:
                closed_session.append(contract)
                continue
            selected.append((contract, info))
        return selected, not_executable, closed_session

    def _record_scan_summary(self, summary: dict[str, Any]) -> None:
        """Keep a scan's summary as the last one and in this New York session's digest list.

        Only the current New York session is retained, so a long-running daemon cannot
        accumulate one summary list per calendar day.
        """
        self.last_scan_summary = summary
        et_today = self.session_start_et().date().isoformat()
        self._session_scan_stats = {et_today: [*self._session_scan_stats.get(et_today, []), summary]}

    async def _record_gated_scan(
        self,
        *,
        decided_at: datetime,
        scope: dict[str, Any],
        trigger: ScanTrigger,
        budget: ScanBudget,
        status: ScanStatus,
        gate: Mapping[str, Any],
        gate_reason: str,
        scheduled_time_et: str | None,
        calendar_block: Mapping[str, Any],
        regime_block: Mapping[str, Any] | None,
        notice: ScanNotice | None,
    ) -> None:
        """A non-dry unrestricted scan the lockout or the regime read gated: its digest summary, its journal
        event with no candidates (a budgeted scan only) and its notice, in one transaction; never raises.

        The summary is recorded first, so a journal failure is noted on it (``scan_journal_error``).
        """
        summary: dict[str, Any] = {
            "scope": scope,
            "trigger": str(trigger),
            "budget": str(budget),
            "status": str(status),
            "scheduled_time_et": scheduled_time_et,
            "gate_reason": gate_reason,
        }
        self._record_scan_summary(summary)
        scan_id = uuid4().hex
        if budget != ScanBudget.NONE:
            await self._journal_scan_ranking(
                scan_id=scan_id,
                decided_at=decided_at,
                budget=budget,
                trigger=trigger,
                status=status,
                gate=gate,
                scheduled_time_et=scheduled_time_et,
                calendar_block=calendar_block,
                regime_block=regime_block,
                funnel=None,
                bar_feeds={},
                notice=notice,
                ranked=[],
                outcomes=[],
                shadow_by_rank=[],
                llm_by_rank=[],
                news_by_rank=[],
                filings_lookup=None,
                signal_ids_by_rank=[],
                card_policy_by_rank=[],
                book_by_rank=[],
                snapshot_key=None,
                dynamic_sources={},
                summary=summary,
            )
        elif notice is not None:
            # Outside the journal contract (no budget), the notice still goes out once per date.
            try:
                et_date = self.session_start_et(decided_at).date().isoformat()
                await append_scan_journal(self.db, et_date=et_date, scan_id=scan_id, payload=None, notice=notice)
            except Exception as exc:
                self._scan_journal_failed(summary, exc)

    async def _skip_scan_for_regime(
        self,
        exc: Exception,
        *,
        dry_run: bool,
        scope: dict[str, Any],
        trigger: ScanTrigger,
        budget: ScanBudget,
        scheduled_time_et: str | None,
        catalog_scan: bool,
        alpha_snapshot: Any,
        calendar_block: Mapping[str, Any],
    ) -> None:
        """End a scan whose regime read raised.

        A non-dry unrestricted scan journals ``regime_unavailable`` (when budgeted), journals the skipped
        catalog (PEAD) decision of a catalog scan and records a gated summary for the digest. Only a scheduled
        suggestion scan queues the New York date's one notice, in the same transaction: it exists to say
        a card slot (and the PEAD decision) was lost, so a swing, operator, chat or CLI scan, whose caller
        gets its own reply or none, never spends it. Every non-dry scan observes SCAN not ready, even
        when journaling raises: a lost scan is a scan failure. A restricted scan's operator reply is its
        caller's. A dry run only logs and prints. Only type names leave here, never the exception's text.
        """
        gate = regime_unavailable_gate(exc)
        errors_text = regime_errors_text(gate["errors"])
        logger.warning(
            "Market regime unavailable (%s); scan skipped",
            errors_text,
            exc_info=not isinstance(exc, RegimeUnavailable),
            extra={"event": "regime_unavailable", "missing": gate["missing"], "errors": gate["errors"]},
        )
        if dry_run:
            print(f"[DRY RUN] Market regime unavailable ({errors_text}); scan skipped.")
            return
        try:
            if not scope["restricted"] and scope["timeframe"] is None:
                at = datetime.now(UTC)
                # The notice says whether the 10:35 PEAD decision was lost too, so ask before journaling it.
                # Only the PEAD source's: the wording names PEAD (an insider watch decision is journaled
                # skipped all the same).
                pead_skipped = (
                    catalog_scan
                    and self.pead_source.skipped(
                        self.config,
                        alpha_snapshot,
                        scheduled_time_et,
                        session=self._today_et(),
                        reason="regime unavailable",
                    )
                    is not None
                )
                await self._record_gated_scan(
                    decided_at=at,
                    scope=scope,
                    trigger=trigger,
                    budget=budget,
                    status=ScanStatus.REGIME_UNAVAILABLE,
                    gate=gate,
                    gate_reason="market regime unavailable",
                    scheduled_time_et=scheduled_time_et,
                    calendar_block=calendar_block,
                    regime_block=unavailable_regime_block(
                        exc, at=at, macro_enabled=self.config.regime.yield_curve_enabled
                    ),
                    notice=regime_unavailable_notice(gate["errors"], at=at, trigger=trigger, pead_skipped=pead_skipped)
                    if trigger == ScanTrigger.SUGGESTION_SCAN
                    else None,
                )
                if catalog_scan:
                    await self._journal_skipped_catalog(alpha_snapshot, scheduled_time_et, reason="regime unavailable")
        finally:
            await self.readiness.observe(
                HealthComponent.SCAN, False, f"Regime unavailable ({errors_text}); scan skipped"
            )

    async def _admit_candidate(
        self,
        candidate: Any,
        *,
        dedup_exempt_setups: frozenset[tuple[str, str, str | None, str | None]],
        current_exposure: float,
        active_positions: list[dict[str, Any]],
        dry_run: bool,
        corporate_actions: CorporateActionsLookup | None,
        filings: FilingsLookup | None,
    ) -> tuple[tuple[Any, Any, Any] | None, AdmissionRefusal | None]:
        """Dedup, account risk and the deterministic evaluation shared by native and drift candidates.

        Returns ``((candidate, det_res, account_risk), None)`` or ``(None, refusal)``. The refusal is
        typed (duplicate, account risk unavailable, or rejected with ``det_res.rejection_rule``) and
        reads as its reason, ``"duplicate"``, ``"account risk unavailable: …"`` or ``"rejected: …"``.
        Any other exception propagates to the caller's own guard.
        """
        # Deduplication check
        dedup_hours = self.config.risk.deduplication_hours
        candidate_tf = getattr(candidate, "timeframe", "4h").lower()
        if candidate_tf in ("15m", "15min", "fifteen_minute"):
            dedup_hours = min(dedup_hours, 2)
        elif candidate_tf in ("1h", "hourly"):
            dedup_hours = min(dedup_hours, 4)

        setup = (candidate.contract, candidate.strategy, candidate.timeframe, candidate.alpha_version)
        is_dup = setup not in dedup_exempt_setups and await self.db.is_duplicate_recent(
            candidate.contract,
            candidate.strategy,
            hours=dedup_hours,
            timeframe=candidate.timeframe,
            alpha_version=candidate.alpha_version,
        )
        if is_dup:
            logger.info(
                "Skipping duplicate signal: %s %s already alerted within %d hours.",
                candidate.contract,
                candidate.strategy,
                dedup_hours,
                extra={
                    "event": "duplicate_signal_skipped",
                    "contract": candidate.contract,
                    "strategy": candidate.strategy,
                },
            )
            return None, AdmissionRefusal(RefusalKind.DUPLICATE, None, "duplicate")

        # Risk evaluation
        account_risk = None
        if not dry_run and requires_account_risk(self.config):
            try:
                if self.ledger is None:
                    raise ValueError("Observed account risk service is unavailable")
                account_risk = await self.ledger.current_risk()
                if account_risk.equity <= 0:
                    raise ValueError("Observed account equity is nonpositive; new entries blocked")
            except ValueError as exc:
                logger.warning(
                    "Candidate blocked: account risk unavailable: %s",
                    exc,
                    extra={"event": "candidate_risk_unavailable", "contract": candidate.contract},
                )
                return None, AdmissionRefusal(
                    RefusalKind.ACCOUNT_RISK_UNAVAILABLE, None, f"account risk unavailable: {exc}"
                )
        # Deterministic pass: it decides which candidates may compete for a card. The
        # winners are re-evaluated in the send phase with the caller's use_llm, and that
        # second result is the one recorded.
        det_res = await self.evaluator.evaluate_candidate(
            candidate,
            current_open_notional=current_exposure,
            use_llm=False,
            active_positions=active_positions,
            current_drawdown_pct=float(account_risk.drawdown_pct) if account_risk else 0.0,
            current_equity=float(account_risk.equity) if account_risk else None,
            corporate_actions=corporate_actions,
            filings=filings,
        )

        if not det_res.approved:
            logger.info(
                "Candidate rejected by risk engine: %s",
                det_res.rejection_reason,
                extra={
                    "event": "candidate_rejected",
                    "phase": "collect",
                    "contract": candidate.contract,
                    "rejection_reason": det_res.rejection_reason,
                    "rejection_rule": det_res.rejection_rule,
                },
            )
            return None, AdmissionRefusal(
                RefusalKind.REJECTED, det_res.rejection_rule, f"rejected: {det_res.rejection_reason}"
            )

        return (candidate, det_res, account_risk), None

    async def _card_stats_snapshot(self, summary: dict[str, Any]) -> CardStatsSnapshot | None:
        """The latest ``card_stats`` snapshot in this scope, read once per scan.

        Evidence only: a failed read is recorded as ``card_stats_error`` and every card then
        states that no statistics are available; it never blocks a card.
        """
        try:
            return await self.card_stats.latest()
        except Exception as exc:
            summary["card_stats_error"] = f"{type(exc).__name__}: {exc}"
            logger.warning(
                "Card statistics unavailable for this scan: %s",
                summary["card_stats_error"],
                extra={"event": "card_stats_read_failed"},
            )
            return None

    async def _shadow_blocks(
        self,
        ranked: list[tuple[Any, Any, Any]],
        datasets: dict[str, Any],
        decided_at: datetime,
        summary: dict[str, Any],
    ) -> list[dict[str, Any] | None]:
        """One shadow block per ranked candidate, or all None if anything fails."""
        started = time.monotonic()
        try:
            return await asyncio.to_thread(self._compute_shadow_blocks, ranked, datasets, decided_at)
        except ValueError as exc:
            # `live_cross_section` raises a plain ValueError when this scan's universe
            # has no completed daily session yet (every symbol's daily frame empty or
            # too short): an anticipated, recoverable gap, not a bug. Log it once at
            # WARNING with no traceback rather than `shadow_ranker_failed`'s ERROR/
            # traceback, which is reserved for a genuinely unexpected exception.
            summary["shadow_ranker_error"] = f"{type(exc).__name__}: {exc}"
            logger.warning("Shadow ranker skipped: %s", exc, extra={"event": "shadow_ranker_skipped"})
            return [None] * len(ranked)
        except Exception as exc:
            summary["shadow_ranker_error"] = f"{type(exc).__name__}: {exc}"
            logger.exception(
                "Shadow ranker failed; ranking and cards are unaffected", extra={"event": "shadow_ranker_failed"}
            )
            return [None] * len(ranked)
        finally:
            summary["shadow_ranker_seconds"] = round(time.monotonic() - started, 3)

    def _compute_shadow_blocks(
        self,
        ranked: list[tuple[Any, Any, Any]],
        datasets: dict[str, Any],
        decided_at: datetime,
    ) -> list[dict[str, Any] | None]:
        """Setup features over this scan's already-fetched daily frames; never refetches.

        The cross-section is every ``universe.groups`` symbol with daily bars in this
        scan (not explicit ``contracts:`` equities), as of the last session completed
        before the scan's New York date -- today's partial bar is excluded -- with
        sectors from the configured universe: the study's inputs (``live_cross_section``).
        """
        daily = {contract: getattr(data, "daily", None) for contract, data in datasets.items()}
        sectors = {entry.symbol: entry.sector for group in self.config.universe.groups.values() for entry in group}
        cs = live_cross_section(daily, sectors, self.session_start_et(decided_at).date())
        artifact = self.config.scan.shadow_ranker_artifact
        ranker = cached_ranker(artifact) if artifact is not None else None
        vectors = [
            setup_features(
                cs,
                symbol=candidate.contract,
                direction=candidate.direction,
                strategy=candidate.strategy,
                timeframe=candidate.timeframe,
                setup_quality=self._setup_quality(candidate),
                entry=det_res.entry_price,
                stop=det_res.stop_loss,
                target=det_res.take_profit,
                atr_14=candidate.atr_14,
            )
            for candidate, det_res, _ in ranked
        ]
        return list(shadow_blocks(vectors, ranker))

    def _journal_filings(
        self, candidate: Any, lookup: FilingsLookup | None, decided_at: datetime
    ) -> dict[str, Any] | None:
        """The candidate's journaled filing-veto summary from the scan's in-memory lookup (no I/O); null for a
        short, a non-equity, a veto that is off or no lookup. Independent of the evaluator's outcome, so a
        candidate rejected before gate 2d still carries it."""
        policy = self.config.filing_veto
        if (
            lookup is None
            or policy.entry_block == "off"
            or normalize_asset_class(str(getattr(candidate, "asset_class", "")))
            != normalize_asset_class(AssetClass.EQUITY)
            or str(candidate.direction).upper() != Direction.LONG
        ):
            return None
        block, _ = filing_veto_evidence(
            lookup,
            candidate.contract,
            decided_at.astimezone(ET_TZ).date(),
            policy,
            exempt=filing_veto_exempt(candidate),
        )
        return journal_filings_block(block)

    async def _journal_scan_ranking(
        self,
        *,
        scan_id: str,
        decided_at: datetime,
        budget: ScanBudget,
        trigger: ScanTrigger,
        status: ScanStatus,
        gate: Mapping[str, Any] | None,
        scheduled_time_et: str | None,
        calendar_block: Mapping[str, Any],
        regime_block: Mapping[str, Any] | None,
        funnel: Mapping[str, Any] | None,
        bar_feeds: Mapping[str, Mapping[str, str | None]],
        notice: ScanNotice | None = None,
        ranked: list[tuple[Any, Any, Any]],
        outcomes: list[str | None],
        shadow_by_rank: list[dict[str, Any] | None],
        llm_by_rank: list[dict[str, Any] | None],
        news_by_rank: list[dict[str, Any] | None],
        filings_lookup: FilingsLookup | None,
        signal_ids_by_rank: list[int | None],
        card_policy_by_rank: list[CardPolicyDecision | None],
        book_by_rank: list[BookSizingDecision | None],
        snapshot_key: str | None,
        dynamic_sources: Mapping[str, str],
        summary: dict[str, Any],
    ) -> None:
        """Append one ``scan_candidates_ranked`` event, plus ``notice``, in its own transaction; never raises.

        A failure records only its type name as ``summary["scan_journal_error"]``.
        """
        try:
            policy = self.config.card_policy
            candidates = [
                {
                    "contract": candidate.contract,
                    "strategy": candidate.strategy,
                    "timeframe": candidate.timeframe,
                    "direction": candidate.direction,
                    "entry": finite_or_none(det_res.entry_price),
                    "stop": finite_or_none(det_res.stop_loss),
                    "target": finite_or_none(det_res.take_profit),
                    "atr_14": finite_or_none(candidate.atr_14),
                    "setup_quality": finite_or_none(self._setup_quality(candidate)),
                    "rank": rank,
                    "outcome": outcomes[rank - 1],
                    "shadow": shadow_by_rank[rank - 1],
                    "llm": llm_by_rank[rank - 1],
                    "news": news_by_rank[rank - 1],
                    # The observed source of each bar frame, beside the scan-level configured ``bars``.
                    "bars_feed": dict(bar_feeds.get(candidate.contract) or {"1d": None, "1h": None, "15m": None}),
                    # The filing-veto evidence the evaluator saw ({status, would_block, category, would_refuse, exempt}); null for a
                    # short, a non-equity, a veto that is off or no lookup. Descriptive, never a gate.
                    "filings": self._journal_filings(candidate, filings_lookup, decided_at),
                    "signal_id": signal_ids_by_rank[rank - 1],
                    "card_policy": journal_block(card_policy_by_rank[rank - 1], policy.mode),
                    "book_sizing": self.book_sizer.journal_block(book_by_rank[rank - 1]),
                    **self._dynamic_tag(candidate.contract, dynamic_sources),
                }
                for rank, (candidate, det_res, _) in enumerate(ranked, 1)
            ]
            payload = {
                "scan_id": scan_id,
                "decided_at": decided_at.isoformat(),
                "scope": "universe",
                # Which caller ran this full-universe scan; never read by ranking or sending.
                "trigger": str(trigger),
                # How the scan ended; ``gate`` names the lockout or the regime failure that ended it early
                # (null when completed). A reader treats an event without ``status`` as completed.
                "status": str(status),
                "gate": None if gate is None else dict(gate),
                # The configured New York time of a scheduled suggestion scan (null otherwise).
                "scheduled_time_et": scheduled_time_et,
                # The union tier-1 calendar check the whole-scan lockout judged.
                "calendar": dict(calendar_block),
                # The regime the whole scan observed (scan-level, like trigger and budget); the
                # outcomes report copies it onto each candidate and buckets by it. Never a gate.
                # Null when the lockout gated the scan before the read.
                "regime": None if regime_block is None else dict(regime_block),
                # The completed scan's collect funnel (``ScanFunnel.journal_block``); null when gated. A
                # reader treats an event without ``funnel`` as unknown.
                "funnel": None if funnel is None else dict(funnel),
                # The scan-bar source (`market_data.bars_feed`, and its request-end delay under `sip_delayed`):
                # it makes the IEX-to-SIP boundary explicit in the evidence. An event without it read the
                # configured feed undelayed.
                "bars": self._scan_bars_block(),
                "budget": str(budget),
                "ranking_key": "setup_quality",
                "card_policy": {
                    "mode": policy.mode,
                    "min_measured_ev": policy.min_measured_ev,
                    "min_mature_cards": policy.min_mature_cards,
                    "snapshot_key": snapshot_key,
                    "unit": NET_EXCESS_UNIT,
                },
                "candidates": candidates,
            }
            et_date = self.session_start_et(decided_at).date().isoformat()
            await append_scan_journal(self.db, et_date=et_date, scan_id=scan_id, payload=payload, notice=notice)
        except Exception as exc:
            self._scan_journal_failed(summary, exc)

    def _scan_bars_block(self) -> dict[str, Any]:
        """``{feed, end_delay_minutes}`` of the scan bars: ``alpaca:sip`` and the delay under ``sip_delayed``, else
        the configured feed and null."""
        market_data = self.config.market_data
        delay = market_data.bars_end_delay
        return {
            "feed": f"alpaca:{market_data.bars_feed}",
            "end_delay_minutes": None if delay is None else delay // timedelta(minutes=1),
        }

    @staticmethod
    def _scan_journal_failed(summary: dict[str, Any], exc: Exception) -> None:
        """Note a failed scan-journal write (event and notice rolled back together) by type name only."""
        summary["scan_journal_error"] = type(exc).__name__
        logger.exception(
            "Scan ranking journal failed; cards and budget are unaffected",
            extra={"event": "scan_journal_failed", "error": type(exc).__name__},
        )

    async def _prepare_catalog(
        self,
        source: CatalogCardSource[Any],
        alpha_snapshot: Any,
        active_positions: list[dict[str, Any]],
        *,
        deadline: float,
    ) -> Any:
        """This session's events from one catalog source, minus owned names; never raises.

        A name is owned by an open position or by a live registry alpha (active or probe)
        whose eligible symbols include it; the source skips it with that reason. Any
        failure (the calendar, the bars, the entry) makes the whole session unavailable,
        as does reaching ``deadline`` (event-loop time): the scan's sources share one
        ``DRIFT_PREPARE_TIMEOUT_SECONDS`` bound, since the reads run under the scan lock
        before the native fetch and a slow provider must not hold the native cards.
        """
        now = datetime.now(UTC)
        session = now.astimezone(ET_TZ).date()
        started = time.monotonic()
        try:
            owned: dict[str, str] = {}
            for position in active_positions:
                owned[str(position["contract"]).strip("/").upper()] = "open position"
            for definition in (*alpha_snapshot.active, *alpha_snapshot.probe):
                for symbol in definition.eligible_symbols or ():
                    owned.setdefault(symbol.strip("/").upper(), f"owned by {definition.alpha_id}")
            async with asyncio.timeout_at(deadline):
                prep = await source.prepare(now=now, snapshot=alpha_snapshot, owned=owned)
        except TimeoutError:
            logger.warning(
                "%s %s preparation exceeded %ss; no %s card this session",
                source.display_name,
                source.card_label,
                DRIFT_PREPARE_TIMEOUT_SECONDS,
                source.card_label,
                extra={
                    "event": f"{source.source_id}_prepare_timeout",
                    "timeout_seconds": DRIFT_PREPARE_TIMEOUT_SECONDS,
                },
            )
            prep = source.unavailable(session, "timeout")
        except Exception as exc:
            logger.exception(
                "%s %s preparation failed; no %s card this session",
                source.display_name,
                source.card_label,
                source.card_label,
                extra={"event": f"{source.source_id}_prepare_failed", "error": type(exc).__name__},
            )
            prep = source.unavailable(session, f"error: {type(exc).__name__}")
        return dataclass_replace(prep, elapsed_seconds=round(time.monotonic() - started, 1))

    async def _journal_skipped_catalog(
        self, alpha_snapshot: Any, scheduled_time_et: str | None, *, reason: str
    ) -> bool:
        """Journal each catalog decision a halted, macro-locked or regime-gated scan never reached; never raises.

        Returns whether any decision was journaled. No catalog notice: the halt and the lockout have
        their own, and the regime notice already says no PEAD decision was made.
        """
        journaled = False
        for source in self.catalog_sources:
            prep = source.skipped(
                self.config, alpha_snapshot, scheduled_time_et, session=self._today_et(), reason=reason
            )
            if prep is None:
                continue
            decision = CatalogDecision(uuid4().hex, prep, {})
            journaled = await self._journal_catalog(source, decision, summary=self.last_scan_summary) or journaled
        return journaled

    async def _journal_catalog(
        self, source: CatalogCardSource[Any], decision: CatalogDecision[Any], *, summary: dict[str, Any]
    ) -> bool:
        """Append one catalog decision (plus its source's notice) in one locked transaction; never raises.

        Returns whether the event was written. A failure is recorded under the source's
        ``<summary_key>_journal_error`` and never touches cards or budgets.
        """
        try:
            workflows = self.db.workflows
            async with self.db.session_factory() as session, session.begin():
                await workflows.lock(session)
                await source.journal(workflows, session, decision)
        except Exception as exc:
            summary[f"{source.summary_key}_journal_error"] = f"{type(exc).__name__}: {exc}"
            logger.exception(
                "%s decision journal failed; cards and budget are unaffected",
                source.display_name,
                extra={"event": f"{source.source_id}_decision_journal_failed"},
            )
            return False
        return True

    async def _select_dynamic_universe(self) -> tuple[DynamicSelection | None, dict[str, AssetInfo], str | None]:
        """This suggestion scan's filtered screener names, or why they are unavailable; never raises.

        Any failure (no source, a screener or asset-list error, the time bound) is logged
        once as ``dynamic_universe_unavailable`` and the scan continues with the static
        universe alone.
        """
        source = self.dynamic_universe
        try:
            if source is None:
                raise RuntimeError(self._dynamic_universe_error or "dynamic universe source is not configured")
            async with asyncio.timeout(DYNAMIC_UNIVERSE_TIMEOUT_SECONDS):
                entries = await source.entries()
                assets = await source.assets()
            selection = select_dynamic(entries, assets, self.config.contracts.keys(), self.config.universe.dynamic)
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            logger.warning(
                "Dynamic universe unavailable; scanning the static universe only: %s",
                error,
                extra={"event": "dynamic_universe_unavailable", "error": error},
            )
            return None, {}, error
        return selection, assets, None

    def _gate_dynamic_members(
        self,
        selection: DynamicSelection,
        selected: list[tuple[str, Any]],
        datasets: Mapping[str, Any],
        coverage_excluded: set[str],
        *,
        reference: StaticReference | None = None,
    ) -> tuple[dict[str, str], dict[str, str], StaticReference | None]:
        """Kept dynamic names -> source (source order, capped), excluded name -> reason, and the reference.

        A dynamic name whose fetch failed or that the coverage gate excluded is dropped
        before the liquidity gate, so it never consumes the ``max_symbols`` cap. The
        liquidity threshold is relative: a percentile of this scan's static universe
        equities' median dollar volumes, from the same bars and so the same feed. Both
        sides count completed sessions only: as of the last session completed before this
        scan's New York date, the date the shadow cross-section uses. Without a reference
        (too few static equities with a full window) every dynamic name is excluded.

        An explicit ``reference`` (an operator ``/scan SYMBOL``, whose scan fetches no
        static bars) replaces the reference measured from this scan's static datasets.
        """
        dynamic_symbols = {entry.symbol for entry in selection.members}
        chosen = {contract for contract, _ in selected}
        excluded: dict[str, str] = {}
        daily: dict[str, Any] = {}
        gated = []
        for entry in selection.members:
            if entry.symbol not in chosen:
                continue  # already reported by the session/executability filters
            data = datasets.get(entry.symbol)
            if isinstance(data, BaseException) or data is None:
                excluded[entry.symbol] = "fetch_failed"
            elif _bars_unavailable(data):
                excluded[entry.symbol] = "fetch_failed"
                logger.warning(
                    "Bars unavailable for %s; counted as fetch_failed",
                    entry.symbol,
                    extra={"event": "scan_bars_unavailable", "contract": entry.symbol},
                )
            elif entry.symbol in coverage_excluded:
                excluded[entry.symbol] = "coverage"
            else:
                daily[entry.symbol] = data.daily
                gated.append(entry)
        dynamic_cfg = self.config.universe.dynamic
        try:
            scan_date = self.session_start_et().date()
            frames = {
                contract: frame
                for contract, data in datasets.items()
                if isinstance(frame := getattr(data, "daily", None), pd.DataFrame) and not frame.empty
            }
            as_of = last_completed_session(frames, scan_date) or scan_date - timedelta(days=1)
            if reference is None:
                equity = normalize_asset_class(AssetClass.EQUITY)
                static_daily = {
                    contract: frames[contract]
                    for contract, info in selected
                    if contract not in dynamic_symbols
                    and contract in frames
                    and normalize_asset_class(str(getattr(info, "asset_class", ""))) == equity
                }
                reference = static_reference(static_daily, dynamic_cfg.min_dollar_volume_static_percentile, as_of=as_of)
            kept, gate_excluded = liquidity_gate(daily, gated, dynamic_cfg, reference=reference, as_of=as_of)
        except Exception:
            logger.exception(
                "Dynamic liquidity gate raised; no dynamic name is scanned this time",
                extra={"event": "dynamic_liquidity_gate_error"},
            )
            kept, gate_excluded = [], dict.fromkeys((entry.symbol for entry in gated), "gate_error")
        if reference is not None and reference.value is None:
            logger.warning(
                "Dynamic liquidity reference unavailable (%d static equities with a full window); "
                "no dynamic name is scanned this time",
                reference.names,
                extra={"event": "dynamic_liquidity_no_reference", "names": reference.names},
            )
        excluded.update(gate_excluded)
        return {entry.symbol: entry.source for entry in kept}, excluded, reference

    async def _journal_dynamic_universe(
        self,
        *,
        scan_id: str,
        selection: DynamicSelection | None,
        dynamic: dict[str, Any],
        summary: dict[str, Any],
    ) -> None:
        """Append one ``dynamic_universe_built`` event in its own transaction; never raises."""
        try:
            built_at = datetime.now(UTC)
            payload = {
                "scan_id": scan_id,
                "built_at": built_at.isoformat(),
                "available": dynamic["available"],
                "error": dynamic["error"],
                "raw_counts": dynamic["raw_counts"],
                "reasons": dynamic["reasons"],
                "members": [
                    {
                        "symbol": entry.symbol,
                        "source": entry.source,
                        "rank": entry.rank,
                        "price": finite_or_none(entry.price),
                        "percent_change": finite_or_none(entry.percent_change),
                    }
                    for entry in (selection.members if selection else ())
                ],
                "scanned": dynamic["members"],
                "excluded": dynamic["excluded"],
                "feed": dynamic["feed"],
                "threshold": dynamic["threshold"],
                "reference": dynamic["reference"],
            }
            et_date = self.session_start_et(built_at).date().isoformat()
            workflows = self.db.workflows
            async with self.db.session_factory() as session, session.begin():
                await workflows.lock(session)
                await workflows.append(
                    session,
                    stream=f"scan/{et_date}",
                    kind=EventKind.DYNAMIC_UNIVERSE_BUILT,
                    payload=payload,
                    key=f"dynamic_universe_built/{scan_id}",
                )
        except Exception as exc:
            summary["dynamic_journal_error"] = f"{type(exc).__name__}: {exc}"
            logger.exception(
                "Dynamic universe journal failed; the scan is unaffected",
                extra={"event": "dynamic_universe_journal_failed"},
            )

    async def _fetch_universe(
        self, instruments: list[tuple[str, Any]], *, include_fifteen_min: bool
    ) -> tuple[dict[str, Any], dict[str, datetime]]:
        """Fetch every instrument's bars with bounded concurrency; failures are returned, not raised.

        Returns the fetched dataset per contract alongside each contract's own fetch
        *receipt* time (when its individual fetch resolved), so the sequential phase can
        stamp its shadow observation with that receipt instead of a scan-wide timestamp
        taken after the whole (potentially minutes-long) fetch phase completes.
        """
        semaphore = asyncio.Semaphore(self.config.market_data.scan_concurrency)
        receipts: dict[str, datetime] = {}

        async def one(contract: str, info: Any):
            async with semaphore:
                result = await asyncio.to_thread(
                    self.data_fetcher.fetch_data,
                    contract,
                    info.ticker,
                    include_fifteen_min=include_fifteen_min,
                )
                receipts[contract] = datetime.now(UTC)
                if isinstance(result, ContractMarketData):
                    result.received_at = receipts[contract]
                return result

        results = await asyncio.gather(*(one(c, i) for c, i in instruments), return_exceptions=True)
        datasets = {contract: result for (contract, _), result in zip(instruments, results, strict=True)}
        return datasets, receipts

    async def process_reconciliation_event(
        self, ev: ReconciliationEvent, active_positions: list[dict[str, Any]] | None = None
    ) -> bool:
        """Process a position exit reconciliation event, closing the position in DB and emitting alerts.

        Returns True if the position was successfully closed, False if already closed or not found.
        """
        if active_positions is None:
            active_positions = await self.db.get_active_positions()

        pos_dict = next((p for p in active_positions if p["id"] == ev.signal_id), None)
        if not pos_dict:
            # Position already closed or does not match
            return False

        # Invariant 1: Do not reconcile entry order fills as exit events
        entry_order_id = str(pos_dict.get("broker_order_id") or "")
        if ev.broker_order_id and entry_order_id and ev.broker_order_id == entry_order_id:
            logger.info(
                "Ignoring exit reconciliation for order %s on position #%d: matches entry order ID (entry confirmation, not exit)",
                ev.broker_order_id,
                ev.signal_id,
            )
            return False

        # Invariant 2: Directional Opposing Side Rule
        # An exit order MUST strictly oppose the position direction (Sell closes LONG, Buy closes SHORT)
        pos_dir = str(pos_dict.get("direction", "")).upper()
        if ev.order_side:
            side_lower = ev.order_side.lower()
            if "sell" in side_lower and pos_dir not in (Direction.LONG, str(Direction.LONG)):
                logger.warning(
                    "Rejecting exit reconciliation: SELL order %s cannot close %s position #%d",
                    ev.broker_order_id,
                    pos_dir,
                    ev.signal_id,
                )
                return False
            if "buy" in side_lower and pos_dir not in (Direction.SHORT, str(Direction.SHORT)):
                logger.warning(
                    "Rejecting exit reconciliation: BUY order %s cannot close %s position #%d",
                    ev.broker_order_id,
                    pos_dir,
                    ev.signal_id,
                )
                return False

        contract = ev.contract or ev.symbol
        status = SignalStatus.CLOSED_WIN if (ev.realized_pnl or 0.0) >= 0 else SignalStatus.CLOSED_LOSS

        strategy = pos_dict.get("strategy", "UNKNOWN")
        entry_price = float(pos_dict.get("entry_price", ev.exit_price))

        logger.info(
            "Position %s %s exited via %s @ %.2f (Realized PnL: $%.2f)",
            contract,
            ev.direction,
            ev.exit_reason,
            ev.exit_price,
            ev.realized_pnl or 0.0,
            extra={
                "signal_id": ev.signal_id,
                "contract": contract,
                "direction": ev.direction,
                "exit_reason": str(ev.exit_reason),
                "exit_price": ev.exit_price,
                "realized_pnl": ev.realized_pnl,
                "broker_order_id": ev.broker_order_id,
            },
        )

        notification = {
            "contract": contract,
            "direction": ev.direction,
            "exit_reason": str(ev.exit_reason),
            "entry_price": entry_price,
            "exit_price": ev.exit_price,
            "realized_pnl": ev.realized_pnl or 0.0,
            "strategy": strategy,
            "quantity": float(pos_dict.get("quantity") or 1.0),
            "asset_class": pos_dict.get("asset_class")
            or (AssetClass.FUTURES if contract.startswith("/") else AssetClass.EQUITY),
        }
        closed = await self.db.close_position(
            notification=notification,
            signal_id=ev.signal_id,
            exit_price=ev.exit_price,
            exit_reason=str(ev.exit_reason),
            realized_pnl=ev.realized_pnl or 0.0,
            status=status,
            broker_exit_order_id=ev.broker_order_id,
            exit_timestamp=ev.exit_timestamp,
        )
        if not closed:
            return False
        self.metrics.inc_counter(
            "trader_orders_filled_total",
            labels={"contract": contract, "direction": str(ev.direction), "exit_reason": str(ev.exit_reason)},
            help_text="Total filled orders count",
        )

        return True

    async def on_stream_trade_update(self, ev: ReconciliationEvent) -> None:
        """Record stream evidence and refresh exact entry/exit orders, including partial fills."""
        if ev.observation is not None:
            await self.db.workflows.observe_orders([OrderObservation.model_validate(ev.observation)])
        await self.db.record_audit(AuditEventType.BROKER_STREAM_UPDATE, ev.model_dump(mode="json"))
        await self.monitor_positions()

    async def sync_entry_executions(self, positions: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if not self.broker.authoritative_positions:
            return positions
        for pos in positions:
            try:
                result = await self.broker.get_entry_execution(pos)
                if result is None or result.fill_price is None or result.filled_quantity is None:
                    continue
                if (
                    math.isclose(float(pos["entry_price"]), result.fill_price, abs_tol=BROKER_PRICE_TOLERANCE)
                    and math.isclose(float(pos["quantity"]), result.filled_quantity, abs_tol=BROKER_PRICE_TOLERANCE)
                    and pos.get("executed_at")
                ):
                    continue
                instrument = self.config.contracts.get(pos["contract"])
                multiplier = instrument.multiplier if instrument else 1.0
                await self.db.update_signal_execution(
                    pos["id"],
                    result.order_id,
                    fill_price=result.fill_price,
                    quantity=result.filled_quantity,
                    executed_at=result.fill_timestamp,
                    notional_value=result.fill_price * result.filled_quantity * multiplier,
                    risk_dollars=abs(result.fill_price - float(pos["stop_loss"])) * result.filled_quantity * multiplier,
                )
                self.metrics.inc_counter("trader_entry_fill_sync_total", help_text="Confirmed entry fill corrections")
            except Exception as exc:
                logger.warning(
                    "Entry reconciliation failed signal=%s order=%s: %s", pos["id"], pos.get("broker_order_id"), exc
                )
                await self.db.record_audit(
                    AuditEventType.ENTRY_SYNC_FAILED,
                    {"broker_order_id": pos.get("broker_order_id"), "error_type": type(exc).__name__},
                    signal_id=pos["id"],
                )
        return await self.db.get_active_positions()

    async def start_trade_stream(self) -> None:
        """Continuously run broker real-time trade stream with exponential backoff auto-reconnect."""
        if not getattr(self.broker, "supports_trade_stream", False):
            logger.debug("Broker does not support real-time trade streaming; stream listener idle.")
            await self._shutdown_event.wait()
            return

        backoff = self.config.broker_stream.reconnect_initial_seconds
        max_backoff = self.config.broker_stream.reconnect_max_seconds
        while not self._shutdown_event.is_set():
            try:
                logger.info("Starting broker real-time trade stream listener...")
                await self.broker.start_trade_stream(self.on_stream_trade_update)
                if not self._shutdown_event.is_set():
                    logger.info("Broker trade stream disconnected cleanly. Reconnecting in %.1fs...", backoff)
                    try:
                        await asyncio.wait_for(self._shutdown_event.wait(), timeout=backoff)
                        break
                    except TimeoutError:
                        pass
                backoff = self.config.broker_stream.reconnect_initial_seconds
            except asyncio.CancelledError:
                logger.info("Broker trade stream task cancelled.")
                break
            except Exception as e:
                logger.warning(
                    "Broker trade stream error: %s. Reconnecting in %.1fs...",
                    e,
                    backoff,
                )
                try:
                    await asyncio.wait_for(self._shutdown_event.wait(), timeout=backoff)
                    break
                except TimeoutError:
                    pass
                backoff = min(backoff * STREAM_RECONNECT_MULTIPLIER, max_backoff)

    async def monitor_positions(self) -> int:
        async with self._reconciliation_lock:
            self._reconciliation_errors = []
            try:
                result = await self._monitor_positions()
            except Exception as exc:
                await self.readiness.observe(HealthComponent.RECONCILIATION, False, type(exc).__name__)
                raise
            evidence = getattr(self.broker, "reconciliation_evidence", [])
            errors = self._reconciliation_errors + [row["error_type"] for row in evidence if "error_type" in row]
            await self.readiness.observe(HealthComponent.RECONCILIATION, not errors, ", ".join(errors))
            return result

    async def _monitor_positions(self) -> int:
        """Periodic position reconciliation loop.

        Detects server-side bracket order fills or simulated price threshold hits,
        records exits in database, and emits Telegram alerts.
        """
        await self.entry_service.recover()
        try:
            self._reconciliation_errors.extend(
                f"trade_lifetimes:{name}" for name in await self.lifetime_service.reconcile()
            )
        except Exception as exc:
            self._reconciliation_errors.append(f"trade_lifetimes:{type(exc).__name__}")
            logger.exception("Trade lifetime reconciliation failed; continuing exact position reconciliation")
        if self.broker.supports_order_journal:
            try:
                tracked = await self.db.get_active_positions()
                views = await self.db.workflows.order_views()
                order_ids = [
                    str(p[key]) for p in tracked for key in ("broker_order_id", "broker_exit_order_id") if p.get(key)
                ]
                order_ids.extend(
                    o.order_id
                    for o in views
                    if o.status not in {"filled", "canceled", "expired", "rejected", "replaced"}
                )
                observations = await self.broker.observe_orders(order_ids)
                await self.db.workflows.observe_orders(observations)
                await self.broker.get_positions()
            except Exception as exc:
                self._reconciliation_errors.append(f"order_journal:{type(exc).__name__}")
                logger.exception("Order journal refresh failed; continuing exact position reconciliation")
                await self.db.record_audit(
                    AuditEventType.RECONCILIATION, {"phase": "order_journal_failed", "error_type": type(exc).__name__}
                )
        if self.broker.authoritative_positions:
            await self.close_service.recover()
        active_positions = await self.sync_entry_executions(await self.db.get_active_positions())
        # Update telemetry metrics
        self.metrics.set_gauge(
            "trader_account_cash_dollars",
            self.config.portfolio.cash,
            help_text="Liquid cash reserve in dollars",
        )
        self.metrics.set_gauge(
            "trader_active_positions_count",
            float(len(active_positions)),
            help_text="Number of active open positions",
        )

        if not active_positions:
            logger.debug("No active positions to monitor.")
            return 0

        logger.info("Monitoring/reconciling %d active position(s)...", len(active_positions))
        closed_count = 0

        reconciliation_events = await self.broker.reconcile_positions(active_positions)
        await self.db.record_audit(
            AuditEventType.RECONCILIATION,
            {
                "active_signal_ids": [p["id"] for p in active_positions],
                "broker_evidence": getattr(self.broker, "reconciliation_evidence", []),
                "exits": [e.model_dump(mode="json") for e in reconciliation_events],
            },
        )
        for ev in reconciliation_events:
            if await self.process_reconciliation_event(ev, active_positions):
                closed_count += 1

        # Check remaining open positions for breakeven and trailing stop updates
        remaining_positions = await self.db.get_active_positions()
        if remaining_positions:
            await self.manage_trailing_stops(remaining_positions)

        return closed_count

    async def manage_trailing_stops(self, active_positions: list[dict[str, Any]]) -> int:
        """Ratchet from initial risk, saving only acknowledged broker stop prices."""
        policy = self.config.trailing_stop
        if not policy.enabled:
            return 0
        closing_symbols = {request["symbol"] for request in await self.db.active_close_requests()}
        updated = 0
        for pos in active_positions:
            contract = pos["contract"]
            if contract.strip("/").upper() in closing_symbols:
                continue
            if self.broker.authoritative_positions and not pos.get("executed_at"):
                continue
            if not policy_trails(pos.get("alpha_policy")):
                continue  # A catalog bracket keeps its original protection for the whole hold.
            try:
                info = self.config.contracts.get(contract)
                if info is None and normalize_asset_class(str(pos.get("asset_class") or "")) == normalize_asset_class(
                    AssetClass.EQUITY
                ):
                    # An unconfigured equity (a dynamic suggestion-universe name) trails with
                    # the default equity policy, exactly as admission sizes it: multiplier 1.
                    info = synthetic_contract(contract, contract)
                if not info:
                    logger.warning("No instrument policy for trailing stop #%s (%s)", pos["id"], contract)
                    continue
                current = await asyncio.to_thread(self.data_fetcher.fetch_latest_price, info.ticker)
                if current is None or not math.isfinite(current) or current <= 0:
                    continue
                entry, old_stop = float(pos["entry_price"]), float(pos["stop_loss"])
                sign = 1 if pos["direction"] == Direction.LONG else -1
                quantity = float(pos["quantity"])
                risk = float(pos.get("risk_dollars") or 0) / (info.multiplier * quantity)
                if risk <= 0:
                    continue
                multiple = sign * (current - entry) / risk
                target, reason = old_stop, StopAdjustmentReason.TRAILING_STOP
                if policy.breakeven_trigger_r is not None and multiple >= policy.breakeven_trigger_r:
                    breakeven = entry + sign * policy.breakeven_buffer_dollars / info.multiplier
                    if sign * (breakeven - target) > 0:
                        target, reason = breakeven, StopAdjustmentReason.BREAKEVEN
                if multiple >= policy.trail_trigger_r:
                    trail = current - sign * max(risk, risk * policy.trail_atr_multiple)
                    if sign * (trail - target) > info.tick_size * policy.trail_step_ticks:
                        target, reason = trail, StopAdjustmentReason.TRAILING_STOP
                if pos.get("alpha_policy"):
                    target = trailing_price(
                        entry, current, old_stop, risk, sign, execution_policy_from_dict(pos["alpha_policy"])
                    )
                    reason = StopAdjustmentReason.TRAILING_STOP
                if target == old_stop:
                    continue
                # One broker update per cycle; never advertise an unconfirmed local stop.
                await self.db.record_audit(
                    AuditEventType.STOP_REPLACEMENT,
                    {
                        "phase": "requested",
                        "entry_order_id": pos.get("broker_order_id"),
                        "old_stop": old_stop,
                        "requested_stop": target,
                        "reason": reason,
                    },
                    signal_id=pos["id"],
                )
                result = await self.broker.modify_order_stop(
                    order_id=pos.get("broker_order_id"),
                    symbol=contract,
                    new_stop_price=target,
                )
                confirmed = result.stop_price if result.stop_price is not None else target
                await self.db.record_audit(
                    AuditEventType.STOP_REPLACEMENT,
                    {
                        "phase": "result",
                        "success": result.success,
                        "order_id": result.order_id,
                        "requested_stop": target,
                        "confirmed_stop": confirmed if result.success else None,
                        "error": result.error_message,
                    },
                    signal_id=pos["id"],
                )
                if not result.success or (self.broker.authoritative_positions and result.stop_price is None):
                    continue
                notification = {
                    "signal_id": pos["id"],
                    "contract": contract,
                    "direction": pos["direction"],
                    "old_stop": old_stop,
                    "new_stop": confirmed,
                    "current_price": current,
                    "reason": reason,
                    "broker_synced": True,
                }
                if not await self.db.update_position_stop(
                    pos["id"], confirmed, reason=reason, notification=notification
                ):
                    continue
                updated += 1
            except Exception:
                logger.exception("Trailing stop update failed for #%s", pos.get("id"))
        return updated

    async def get_positions_report(self) -> PositionsReport:
        """Value the account using a single broker snapshot, preserving source and differences."""
        tracked = await self.db.get_active_positions()
        views: list[PositionView] = []
        notes: list[str] = []
        differences: list[dict[str, Any]] = []
        source = "Estimated from latest market trades"
        if self.broker.authoritative_positions:
            source = f"{type(self.broker).__name__} account valuation"
            try:
                broker_positions = await self.broker.get_positions()
            except Exception as exc:
                await self.db.record_audit(
                    AuditEventType.VALUATION_FAILED, {"source": source, "error_type": type(exc).__name__}
                )
                raise RuntimeError("Broker positions unavailable; retry /positions shortly.") from exc
            for bp in broker_positions:
                matches = [
                    p for p in tracked if p["contract"].strip("/") == bp.symbol and p["direction"] == str(bp.direction)
                ]
                pos = matches[0] if len(matches) == 1 else None
                if not pos:
                    notes.append(
                        f"{bp.symbol}: broker position has {len(matches)} matching tracked signals; shown once at account level."
                    )
                elif not math.isclose(float(pos["quantity"]), bp.quantity, abs_tol=BROKER_QUANTITY_TOLERANCE):
                    notes.append(f"{bp.symbol}: tracked quantity {pos['quantity']:g}; broker quantity {bp.quantity:g}.")
                differences.append(
                    {
                        "symbol": bp.symbol,
                        "signal_ids": [p["id"] for p in matches],
                        "tracked_entries": [p["entry_price"] for p in matches],
                        "broker": bp.model_dump(mode="json"),
                    }
                )
                views.append(
                    PositionView(
                        id=pos["id"] if pos else 0,
                        contract=bp.symbol,
                        direction=str(bp.direction),
                        quantity=bp.quantity,
                        entry_price=bp.entry_price,
                        current_price=bp.current_price,
                        unrealized_pnl=bp.unrealized_pnl,
                        stop_loss=float(pos["stop_loss"]) if pos else None,
                        take_profit=float(pos["take_profit"]) if pos else None,
                        strategy=pos["strategy"] if pos else "Broker account",
                        executed_at=pos.get("executed_at") if pos else None,
                    )
                )
            broker_symbols = {bp.symbol for bp in broker_positions}
            notes.extend(
                f"Signal #{pos['id']} {pos['contract']}: tracked order has no open broker position (awaiting fill or reconciliation)."
                for pos in tracked
                if pos["contract"].strip("/") not in broker_symbols
            )
            ca_lookup = await self._corporate_actions_lookup(datetime.now(UTC))
            if ca_lookup is not None:
                if ca_lookup.status != "ok":
                    notes.append(f"Corporate-action evidence {ca_lookup.status}.")
                else:
                    policy = self.config.corporate_actions
                    today = datetime.now(ET_TZ).date()
                    for bp in broker_positions:
                        if bp.asset_class != AssetClass.EQUITY:
                            continue
                        if not ca_lookup.covers(bp.symbol):
                            # Never checked: the worker adds tracked equity positions on its next daily run.
                            notes.append(f"{bp.symbol}: corporate-action evidence does not cover this symbol yet.")
                            continue
                        window = between(
                            ca_lookup.actions,
                            bp.symbol,
                            today - timedelta(days=policy.post_days),
                            today + timedelta(days=policy.notes_horizon_days),
                        )
                        notes.extend(position_note(action, today) for action in window)
        else:
            for pos in tracked:
                contract = pos["contract"]
                instrument = self.config.contracts.get(contract)
                multiplier = instrument.multiplier if instrument else 1.0
                entry, qty = float(pos["entry_price"]), float(pos.get("quantity") or 1.0)
                price = await asyncio.to_thread(
                    self.data_fetcher.fetch_latest_price, instrument.ticker if instrument else contract
                )
                pnl = (
                    None
                    if price is None
                    else (price - entry) * multiplier * qty * (1 if pos["direction"] == Direction.LONG else -1)
                )
                views.append(
                    PositionView(
                        id=pos["id"],
                        contract=contract,
                        direction=pos["direction"],
                        quantity=qty,
                        entry_price=entry,
                        current_price=price,
                        stop_loss=float(pos["stop_loss"]),
                        take_profit=float(pos["take_profit"]),
                        unrealized_pnl=pnl,
                        multiplier=multiplier,
                        strategy=pos.get("strategy", ""),
                        executed_at=pos.get("executed_at"),
                    )
                )
        as_of = datetime.now(UTC).isoformat(timespec="seconds")
        total = sum(v.unrealized_pnl for v in views if v.unrealized_pnl is not None)
        total_pnl = round(total, 2) if all(v.unrealized_pnl is not None for v in views) else None
        stats = await self.db.get_closed_positions_stats()
        await self.db.record_audit(
            AuditEventType.POSITIONS_VALUATION,
            {
                "source": source,
                "as_of": as_of,
                "positions": differences,
                "notes": notes,
                "total_unrealized_pnl": total_pnl,
            },
        )
        return PositionsReport(
            positions=views,
            total_unrealized_pnl=total_pnl,
            total_realized_pnl=float(stats.get("total_pnl", 0)),
            active_count=len(views),
            source=source,
            as_of=as_of,
            notes=" ".join(notes),
        )

    async def show_positions(self) -> None:
        """Display active positions in terminal."""
        report = await self.get_positions_report()
        print(TerminalFormatter.format_positions_table(report))

    async def get_positions_summary_html(self) -> str:
        """Format HTML message of tracked positions for Telegram /positions."""
        report = await self.get_positions_report()
        return TelegramHtmlFormatter.format_positions_html(report)

    async def flatten_positions(self, confirm: bool = False) -> str:
        if not confirm:
            return html.escape(await self.close_service.preview())
        async with self._reconciliation_lock:
            response = await self.close_service.flatten()
            positions = await self.sync_entry_executions(await self.db.get_active_positions())
            for event in await self.broker.reconcile_positions(positions):
                await self.process_reconciliation_event(event, positions)
            return html.escape(response)

    async def cancel_resting_entry(self, signal_id: int, confirm: bool = False) -> RestingCancelResult:
        """Operator cancel (Telegram /cancel, CLI ``cancel``); confirming serializes with reconciliation."""
        if not confirm:
            return await self.lifetime_service.cancel_resting_entry(signal_id, confirm=False)
        async with self._reconciliation_lock:
            return await self.lifetime_service.cancel_resting_entry(signal_id, confirm=True)

    async def close_position_manual(
        self, signal_id: int, exit_price: float | None = None, *, allow_queued: bool = False
    ) -> str:
        """Manually close a position (via Telegram /close or CLI)."""
        pos = await self.db.get_signal_by_id(signal_id)
        if not pos:
            return TelegramHtmlFormatter.format_manual_close_html(
                ManualCloseResultView(
                    signal_id=signal_id,
                    contract="",
                    direction="",
                    exit_price=0.0,
                    realized_pnl=0.0,
                    success=False,
                    error_message=f"Signal #{signal_id} not found.",
                )
            )
        if pos["status"] != SignalStatus.EXECUTED:
            return TelegramHtmlFormatter.format_manual_close_html(
                ManualCloseResultView(
                    signal_id=signal_id,
                    contract=pos.get("contract", ""),
                    direction=pos.get("direction", ""),
                    exit_price=0.0,
                    realized_pnl=0.0,
                    success=False,
                    error_message=f"Signal #{signal_id} is in status {pos['status']} (only EXECUTED positions can be closed).",
                )
            )

        if self.broker.authoritative_positions:
            async with self._reconciliation_lock:
                response = await self.close_service.close_signal(signal_id, allow_queued=allow_queued)
                positions = await self.sync_entry_executions(await self.db.get_active_positions())
                for event in await self.broker.reconcile_positions(positions):
                    await self.process_reconciliation_event(event, positions)
                updated = await self.db.get_signal_by_id(signal_id)
                if updated and updated["status"] in (SignalStatus.CLOSED_WIN, SignalStatus.CLOSED_LOSS):
                    return TelegramHtmlFormatter.format_manual_close_html(
                        ManualCloseResultView(
                            signal_id=signal_id,
                            contract=updated["contract"],
                            direction=updated["direction"],
                            exit_price=updated["exit_price"],
                            realized_pnl=updated["realized_pnl"],
                            success=True,
                        )
                    )
                return html.escape(response)

        contract = pos["contract"]
        direction = pos["direction"].upper()
        entry = float(pos["entry_price"])
        qty = float(pos.get("quantity") or 1.0)
        contract_info = self.config.contracts.get(contract)
        multiplier = contract_info.multiplier if contract_info else (5.0 if contract.startswith("/") else 1.0)
        ticker = (
            contract_info.ticker
            if contract_info
            else (f"{contract.strip('/').upper()}=F" if contract.startswith("/") else contract)
        )

        if exit_price is not None:
            final_exit = exit_price
        else:
            live = await asyncio.to_thread(self.data_fetcher.fetch_latest_price, ticker)
            final_exit = live if live is not None else entry

        if direction == Direction.LONG:
            realized_pnl = round((final_exit - entry) * multiplier * qty, 2)
        else:
            realized_pnl = round((entry - final_exit) * multiplier * qty, 2)

        logger.info(
            "Manual close requested for signal #%d (%s %s %g qty) at %.2f (PnL: $%.2f)",
            signal_id,
            contract,
            direction,
            qty,
            final_exit,
            realized_pnl,
            extra={
                "event": "manual_close_request",
                "signal_id": signal_id,
                "contract": contract,
                "direction": direction,
                "quantity": qty,
                "entry_price": entry,
                "exit_price": final_exit,
                "realized_pnl": realized_pnl,
            },
        )

        # Close position at broker
        try:
            await self.broker.close_position(
                contract=contract,
                symbol=contract,
                exit_reason=ExitReason.MANUAL_CLOSE,
                exit_price=final_exit,
                quantity=qty,
            )
        except Exception as e:
            logger.warning(
                "Broker close_position exception for %s: %s",
                contract,
                e,
                extra={"contract": contract, "error": str(e)},
            )

        status = SignalStatus.CLOSED_WIN if realized_pnl >= 0 else SignalStatus.CLOSED_LOSS
        await self.db.close_position(
            signal_id=signal_id,
            exit_price=final_exit,
            exit_reason=ExitReason.MANUAL_CLOSE,
            realized_pnl=realized_pnl,
            status=status,
        )

        view = ManualCloseResultView(
            signal_id=signal_id,
            contract=contract,
            direction=direction,
            exit_price=final_exit,
            realized_pnl=realized_pnl,
            quantity=qty,
            success=True,
        )
        return TelegramHtmlFormatter.format_manual_close_html(view)

    async def execute_signal_by_id(
        self, signal_id: int, quantity: float | None = None, *, trigger: EntryTrigger = EntryTrigger.TAP
    ) -> ExecutionReply:
        """
        Execute an approved trade setup by signal ID.
        Submits bracket orders to the active broker and registers the position in the database.
        Optionally overrides the order quantity with operator-selected tier size.

        With card freshness enabled, the card is first re-assessed at tap time (current
        price, session and gates). Only an ``EXECUTE`` outcome continues into the unchanged
        entry authorization with the original bracket; the assessment never authorizes.
        """
        await self.check_halt_state()
        if self.is_halted:
            logger.warning(
                "Signal execution rejected: Emergency kill switch active (%s).",
                self.halt_reason,
                extra={"event": "trading_halted_execution_blocked", "signal_id": signal_id, "reason": self.halt_reason},
            )
            return ExecutionReply(
                False,
                f"🛑 <b>Execution Blocked:</b> Emergency trading halt active ({html.escape(str(self.halt_reason))}). "
                "Use /resume to unhalt.",
            )

        sig = await self.db.get_signal_by_id(signal_id)
        if not sig:
            return ExecutionReply(False, f"❌ Signal #{signal_id} not found in database.")

        if sig["status"] != SignalStatus.PENDING:
            return await self._not_pending_reply(sig)

        contract = sig["contract"]
        direction = sig["direction"].upper()
        contract_info = self.config.contracts.get(contract)
        asset_class = sig.get("asset_class") or (
            contract_info.asset_class
            if contract_info
            else (AssetClass.FUTURES if contract.startswith("/") else AssetClass.EQUITY)
        )
        ticker = (
            contract_info.ticker
            if contract_info
            else (f"{contract.strip('/').upper()}=F" if contract.startswith("/") else contract)
        )

        multiplier = contract_info.multiplier if contract_info else (1.0 if asset_class == AssetClass.EQUITY else 5.0)
        if quantity is not None and (not math.isfinite(quantity) or quantity <= 0):
            return ExecutionReply(False, "Execution Rejected: quantity must be finite and positive.")
        target_qty = float(quantity) if quantity is not None else float(sig.get("quantity") or 1.0)
        entry_price = float(sig["entry_price"])
        stop_loss = float(sig["stop_loss"])
        take_profit = float(sig["take_profit"])
        stop_dist = abs(entry_price - stop_loss)
        notional_value = round(entry_price * multiplier * target_qty, 2)
        risk_dollars = round(stop_dist * multiplier * target_qty, 2)

        req = OrderRequest(
            signal_id=signal_id,
            contract=contract,
            symbol=contract,
            ticker=ticker,
            asset_class=asset_class,
            direction=direction,
            entry_price=entry_price,
            stop_loss=stop_loss,
            take_profit=take_profit,
            quantity=target_qty,
            # Explicit, not the field default: a DAY bracket would drop its legs at the close, so the
            # session bound comes from the lifetime service's cancel, never from the order itself.
            time_in_force=TimeInForce.GTC,
        )
        if self.config.execution.card_freshness.enabled:
            tick_size = (
                contract_info.tick_size if contract_info else (0.01 if asset_class == AssetClass.EQUITY else 0.25)
            )
            refusal = await self._assess_card_tap(
                sig,
                req,
                ticker=ticker,
                asset_class=str(asset_class),
                multiplier=multiplier,
                tick_size=tick_size,
                trigger=trigger,
            )
            if refusal is not None:
                return refusal
        item, reason = await self.entry_service.authorize(req, trigger=trigger)
        if item is None:
            return ExecutionReply(False, f"⚠️ <b>Execution Rejected:</b> {html.escape(reason)}")
        if item.status in (WorkStatus.QUEUED, WorkStatus.CHECKING):
            return ExecutionReply(
                False,
                f"⏳ Entry #{signal_id} queued as <code>{item.id}</code>. Fresh checks precede submission; final status will be notified.",
            )
        if item.status in (WorkStatus.SUBMITTING, WorkStatus.UNKNOWN):
            return ExecutionReply(
                False, f"⚠️ Entry #{signal_id} awaiting exact broker lookup ({item.id}). No automatic resubmission."
            )
        result = item.result
        view = ExecutionResultView(
            signal_id=signal_id,
            contract=contract,
            direction=direction,
            quantity=target_qty,
            fill_price=result.get("fill_price"),
            order_id=result.get("order_id"),
            notional_value=notional_value,
            risk_dollars=risk_dollars,
            stop_loss=stop_loss,
            take_profit=take_profit,
            execution_mode=self.config.execution_mode.upper(),
            success=item.status == WorkStatus.ACCEPTED,
            error_message=result.get("error_message"),
        )
        return ExecutionReply(item.status == WorkStatus.ACCEPTED, TelegramHtmlFormatter.format_execution_html(view))

    async def _not_pending_reply(self, sig: dict[str, Any]) -> ExecutionReply:
        """Refuse a tap on a card that is no longer ``PENDING``, saying what the operator can do next.

        An expired card's reply adds the next regular open only while
        ``agentic_trader.risk.entry_session_open`` refuses entries in the contract's current
        session (closed, or outside regular hours when ``session.enforce_rth`` is set): until
        then a Re-evaluate would be refused too.
        """
        signal_id, status, contract = sig["id"], sig["status"], sig["contract"]
        if status != SignalStatus.EXPIRED:
            return ExecutionReply(
                False, f"❌ Signal #{signal_id} is in status <b>{status}</b> (only PENDING signals can be executed)."
            )
        # EXPIRED by the session-close sweep, a MISSED/EXPIRED tap or a REPRICE -- the card
        # may still show Execute/Dismiss (a duplicate message, a strike not yet delivered or
        # one Telegram could not apply). Say only that it is no longer live, never why.
        name = html.escape(contract)
        text = f"⌛ Card #{signal_id} is no longer live (expired)."
        if (live := await self.db.live_signal_id(contract)) is not None:
            # E.g. its REPRICE replacement: point there; a re-evaluation would be refused.
            return ExecutionReply(False, f"{text} Card #{live} for {name} is live.")
        limits = RiskLimits.from_config(self.config)
        try:
            async with asyncio.timeout(TAP_CHECK_TIMEOUT_SECONDS):
                info = await self.session_provider.get_session_info(contract)
            if entry_session_open(info.is_open, info.is_rth, limits.enforce_rth) is not None:
                text += f"\n{self._next_open_text(info)}"
        except Exception:
            # The reply is informational; an unavailable session only omits the next open.
            logger.warning(
                "Session unavailable for the reply to a tap on expired card #%d",
                signal_id,
                exc_info=True,
                extra={"event": "card_expired_reply_session_failed", "signal_id": signal_id},
            )
        # Re-evaluate covers configured contracts only (a dynamic name is not one).
        return ExecutionReply(False, text, offer_reevaluate=contract in self.config.contracts)

    async def _current_status_reply(self, signal_id: int) -> ExecutionReply:
        """A conditional transition lost a race: report the card's current status instead."""
        current = await self.db.get_signal_by_id(signal_id)
        if current is None:
            return ExecutionReply(False, f"❌ Signal #{signal_id} not found in database.")
        return await self._not_pending_reply(current)

    @staticmethod
    def _next_open_text(info: Any) -> str:
        """The next regular open in UTC and New York time, or an explicit unavailability."""
        next_open = getattr(info, "next_open", None)
        if isinstance(next_open, datetime) and next_open.utcoffset() is not None:
            return (
                f"Next regular open: {next_open.astimezone(UTC):%Y-%m-%d %H:%M} UTC "
                f"({next_open.astimezone(ET_TZ):%H:%M} NY)."
            )
        return "Next regular open: unavailable."

    @staticmethod
    def _next_open_sentence(info: Any) -> str:
        """The WAITING reply's tail: the next regular open in UTC, or an explicit unavailability."""
        next_open = getattr(info, "next_open", None)
        if isinstance(next_open, datetime) and next_open.utcoffset() is not None:
            return f"Next regular open {next_open.astimezone(UTC):%Y-%m-%d %H:%M} UTC."
        return "Next regular open unavailable."

    @staticmethod
    def _policy_locked(candidate: Any, *, probe: bool = False) -> bool:
        """A versioned alpha card (``alpha_version``/``alpha_policy``); with ``probe``, a paper probe too."""
        locked = bool(getattr(candidate, "alpha_version", None) or getattr(candidate, "alpha_policy", None))
        return locked or (probe and bool(getattr(candidate, "probe", False)))

    def _extends_validity(self, candidate: Any, *, drift: bool) -> bool:
        """Whether this candidate's card is valid until the next session's close (docs/card-evidence.md#card-validity).

        Only with tap re-assessment on: without it, admission's signal-age bound refuses a next-day tap.
        """
        validity = effective_validity(
            self.config.card_policy.validity,
            asset_class=str(getattr(candidate, "asset_class", "")),
            policy_locked=self._policy_locked(candidate),
            probe=bool(getattr(candidate, "probe", False)),
            drift=drift,
        )
        return self.config.execution.card_freshness.enabled and validity == "next_session_close"

    async def _card_valid_until(self, contract: str, *, extend: bool = False) -> str | None:
        """ISO close of the session a card is issued in, or None when unknown.

        Recorded only while ``agentic_trader.risk.entry_session_open`` allows entries in
        the contract's current session (open, and within regular hours when
        ``session.enforce_rth`` is set; ``is_open``/``is_rth`` must be real booleans) and
        the provider's ``next_close`` is timezone-aware and still ahead. An extended-hours
        session can report a close that already passed (the CME evening session reports
        that day's 17:00 ET halt), which would expire the card at its first tap. Otherwise a
        card without ``valid_until`` conservatively expires when the New York date changes.
        With ``extend`` the recorded close is the next trading day's regular close
        (``next_regular_close_after``); an unavailable calendar keeps today's close.
        """
        try:
            info = await self.session_provider.get_session_info(contract)
        except Exception:
            logger.warning(
                "Session close unavailable for %s; card recorded without valid_until",
                contract,
                exc_info=True,
                extra={"event": "card_valid_until_unavailable", "contract": contract},
            )
            return None
        close = getattr(info, "next_close", None)
        session_open = (
            entry_session_open(
                getattr(info, "is_open", False) is True,
                getattr(info, "is_rth", False) is True,
                RiskLimits.from_config(self.config).enforce_rth,
            )
            is None
        )
        now = datetime.now(UTC)
        if not (session_open and isinstance(close, datetime) and close.utcoffset() is not None and close > now):
            return None
        if extend:
            later = await next_regular_close_after(getattr(self.session_provider, "calendar", None), now)
            if later is not None and later > close:
                return later.isoformat()
            logger.warning(
                "Next regular close unavailable for %s; the card keeps today's close",
                contract,
                extra={"event": "card_next_close_unavailable", "contract": contract},
            )
        return close.astimezone(UTC).isoformat()

    async def _tap_price(self, ticker: str, tick_size: float) -> float | None:
        """The latest trade, tick-aligned, or None when unavailable (off the event loop)."""
        try:
            raw = await asyncio.to_thread(self.data_fetcher.fetch_latest_price, ticker)
        except Exception:
            logger.warning(
                "Tap-time price fetch failed for %s", ticker, exc_info=True, extra={"event": "card_tap_price_failed"}
            )
            return None
        try:
            price = float(raw) if raw is not None else None
        except TypeError, ValueError:
            return None
        if price is None or not math.isfinite(price) or price <= 0:
            return None
        rounded = round_to_tick(price, tick_size)
        return rounded if rounded > 0 else None

    async def _news_blocks(
        self,
        ranked: list[tuple[Any, Any, Any]],
        *,
        use_llm: bool,
        excluded_ranks: frozenset[int] = frozenset(),
    ) -> list[dict[str, Any] | None]:
        """One news block per ranked equity candidate (futures candidates get None); never raises.

        One fetch per scan; scoring follows rank order up to ``news.max_scored_per_scan``, and a scan without
        the LLM (``use_llm=False``) scores nothing, so its blocks keep counts and headlines only. Any failure
        of the step yields ``unavailable`` blocks carrying the exception type name only. A candidate whose
        1-based rank is in ``excluded_ranks`` (a broad-index ETF that cannot be carded, a catalog card whose
        source carries no news) gets None and is not fetched or scored, even when another card on the same
        symbol is.
        """
        blocks: list[dict[str, Any] | None] = [None] * len(ranked)
        service = self.news_context
        if service is None or not ranked:
            return blocks
        wanted = [
            candidate.contract
            for rank, (candidate, _det, _risk) in enumerate(ranked, 1)
            if rank not in excluded_ranks and "/" not in candidate.contract
        ]
        if not wanted:
            return blocks
        score_first = self.config.news.max_scored_per_scan if use_llm else 0
        try:
            found = await service.for_symbols(wanted, score_first=score_first)
            if not isinstance(found, dict):
                raise TypeError("news service returned a non-mapping")
        except Exception as exc:
            logger.exception("News context failed; cards are unaffected", extra={"event": "news_context_failed"})
            # Keyed like the service's own blocks, so a lower-case or padded contract still finds its block.
            found = {
                symbol.strip().upper(): unavailable_block(self.config.news, type(exc).__name__) for symbol in wanted
            }
        for index, (candidate, _det, _risk) in enumerate(ranked):
            # An excluded rank gets no block, even when it shares a fetched candidate's symbol.
            if index + 1 not in excluded_ranks and candidate.contract in wanted:
                blocks[index] = found.get(candidate.contract.strip().upper())
        return blocks

    async def _corporate_actions_lookup(self, now: datetime) -> CorporateActionsLookup | None:
        """The latest capture as one frozen read; None when the feature is off; a read failure is ``unavailable``."""
        policy = self.config.corporate_actions
        if not policy.enabled:
            return None
        try:
            return await self.corporate_actions.lookup(now=now, max_age_seconds=policy.max_age_seconds)
        except Exception:
            logger.exception("Corporate-action lookup failed", extra={"event": "corporate_actions_lookup_failed"})
            return CorporateActionsLookup("unavailable", None, ())

    async def _filings_lookup(self, now: datetime) -> FilingsLookup | None:
        """The latest filings-capture pass as one frozen read; None when the veto is off; a read failure (or an
        unreadable pass) is ``unavailable``, which never refuses."""
        policy = self.config.filing_veto
        if policy.entry_block == "off":
            return None
        try:
            return FilingsLookup.build(await self.filings_capture.latest(), now, policy.max_age_seconds)
        except Exception as exc:
            logger.warning(
                "Filings lookup failed (%s); filing veto evidence unavailable",
                type(exc).__name__,
                exc_info=exc,
                extra={"event": "filings_lookup_failed", "error_type": type(exc).__name__},
            )
            return FilingsLookup("unavailable", None)

    async def _earnings_blackout_reason(self, contract: str, now: datetime) -> str | None:
        """The evaluator's equity earnings gate: the same resolver (live, then capture) and unknown policy."""
        blackout_days = self.config.risk.earnings_blackout_days
        if blackout_days <= 0 or self.earnings_calendar is None:
            return None
        lookup = await resolve_earnings(
            contract, now, blackout_days, live=self.earnings_calendar, captures=self.earnings_captures
        )
        reason = earnings_blackout_reason(
            lookup, contract, now, blackout_days, unknown=self.config.risk.earnings_calendar_unknown
        )
        return f"Earnings Blackout: {reason}" if reason else None

    async def _corporate_action_reason(self, contract: str, now: datetime) -> str | None:
        """The evaluator's corporate-action gate at tap time: enforce refuses; preview, stale evidence and a symbol
        the capture never requested (uncovered) never do."""
        policy = self.config.corporate_actions
        if policy.entry_block != "enforce":
            return None
        ca_lookup = await self._corporate_actions_lookup(now)
        if ca_lookup is None or ca_lookup.status != "ok" or not ca_lookup.covers(contract):
            return None
        rejection = corporate_action_block(
            ca_lookup.actions,
            contract,
            now.astimezone(ET_TZ).date(),
            pre_days=policy.pre_days,
            post_days=policy.post_days,
        )
        return rejection.reason if rejection is not None else None

    async def _filing_veto_reason(
        self, contract: str, direction: str, now: datetime, sig: Mapping[str, Any]
    ) -> str | None:
        """The evaluator's filing veto at tap time: enforce refuses a long; preview, a short, a non-native card
        (catalog, probe or alpha: `_release_exit_scope`, checked before any read), stale or missing evidence
        and a symbol the latest pass did not cover (uncovered) never do."""
        policy = self.config.filing_veto
        if policy.entry_block != "enforce" or str(direction).upper() != Direction.LONG:
            return None
        if self._release_exit_scope(sig) != NATIVE_SCOPE:
            return None
        lookup = await self._filings_lookup(now)
        if lookup is None or lookup.status != "ok" or not lookup.covers(contract):
            return None
        _, rejection = filing_veto_evidence(lookup, contract, now.astimezone(ET_TZ).date(), policy)
        return rejection.reason if rejection is not None else None

    async def _tap_gate_reason(
        self, request: OrderRequest, sig: dict[str, Any], regime: Any, *, asset_class: str, now: datetime
    ) -> str | None:
        """First failing tap-time gate: macro/regime/reward:risk, then the equity earnings, corporate-action and
        filing-veto gates."""
        assert request.entry_price is not None and request.stop_loss is not None
        # Degenerate levels are MISSED by the assessment itself; the macro gate divides by the risk.
        if abs(request.entry_price - request.stop_loss) > 0:
            reason = await self._macro_gate(request, sig, regime, now=now)
            if reason:
                return reason
        if asset_class.upper() == AssetClass.EQUITY:
            reason = await self._earnings_blackout_reason(sig["contract"], now)
            reason = reason or await self._corporate_action_reason(sig["contract"], now)
            return reason or await self._filing_veto_reason(sig["contract"], sig["direction"], now, sig)
        return None

    async def _journal_card_tap(
        self,
        signal_id: int,
        assessment: CardAssessment,
        tapped_at: datetime,
        *,
        applied: bool,
        policy_locked: bool,
        new_signal_id: int | None = None,
        trigger: EntryTrigger = EntryTrigger.TAP,
    ) -> None:
        """Journal the assessment after its state transition, so the evidence matches the final state.

        ``applied`` is True when the outcome took effect: EXECUTE was handed to entry
        authorization (whose own outcome the entry workflow journals), REPRICE recorded its
        replacement, MISSED/EXPIRED expired the card. False means a conditional transition
        lost a race and the card's state is whatever the winner left.
        """
        payload = {
            "signal_id": signal_id,
            "outcome": str(assessment.outcome),
            "reason": assessment.reason,
            "age_seconds": round(assessment.age_seconds, 3),
            "price": assessment.price,
            "r_consumed": assessment.r_consumed,
            "tapped_at": tapped_at.isoformat(),
            "applied": applied,
            "new_signal_id": new_signal_id,
            "policy_locked": policy_locked,
            "entry_trigger": str(trigger),
        }
        logger.info(
            "Card #%d tap assessed: %s (%s)",
            signal_id,
            assessment.outcome,
            assessment.reason,
            extra={"event": EventKind.CARD_TAP_ASSESSED, **payload},
        )
        try:
            await self.db.workflows.record_card_tap(signal_id, payload)
        except Exception:
            # Evidence only: a journal failure must never block or alter the tap.
            logger.exception(
                "Card tap assessment journal failed", extra={"event": "card_tap_journal_failed", "signal_id": signal_id}
            )

    async def _replacement_card(
        self,
        sig: dict[str, Any],
        assessment: CardAssessment,
        *,
        price: float,
        base_quantity: float,
        asset_class: str,
        multiplier: float,
        issued_at: datetime,
        regime: Any,
    ) -> tuple[dict[str, Any] | None, str]:
        """``replace_signal`` arguments for a re-priced card, or None with the MISSED reason.

        Same stop, target and thesis; entry at the (tick-aligned) current price; size
        re-derived from ``base_quantity``'s risk dollars (the tapped tier, else the card's
        own size), capped by its notional. The notification mirrors the scan's card payload
        so the outbox delivers it exactly like a scan card.
        """
        signal_id = int(sig["id"])
        entry, stop, target = float(sig["entry_price"]), float(sig["stop_loss"]), float(sig["take_profit"])
        quantity = reprice_quantity(
            original_quantity=base_quantity,
            entry=entry,
            stop=stop,
            new_entry=price,
            multiplier=multiplier,
            # Fractional shares/contracts are never offered, except for crypto.
            whole_units=asset_class.upper() != AssetClass.CRYPTO,
        )
        if quantity <= 0:
            return None, "Missed: the re-priced size rounds to zero."
        quantity = self._capped_replacement_quantity(
            quantity, price=price, stop=stop, multiplier=multiplier, asset_class=asset_class, regime=regime
        )
        if quantity <= 0:
            return None, "Missed: the per-trade caps leave no size for a re-priced card."
        stop_distance, target_distance = abs(price - stop), abs(target - price)
        risk_dollars = round(stop_distance * multiplier * quantity, 2)
        reward_dollars = round(target_distance * multiplier * quantity, 2)
        notional_value = round(price * multiplier * quantity, 2)
        try:
            original = LLMTradeEvaluation.model_validate_json(sig.get("raw_response") or "")
            rebuilt = LLMTradeEvaluation.model_validate(
                {
                    **original.model_dump(),
                    "entry_price": price,
                    "quantity": quantity,
                    "stop_distance_points": stop_distance,
                    "target_distance_points": target_distance,
                    # Two decimals, as the evaluator approves and `meets_min_reward_risk` compares.
                    "risk_reward_ratio": round(target_distance / stop_distance, 2),
                    "risk_dollars": risk_dollars,
                    "reward_dollars": reward_dollars,
                    "notional_value": notional_value,
                    "effective_leverage": round(notional_value / self.config.portfolio.cash, 2),
                    # Tiers were sized at the old entry; the replacement offers its own size only.
                    "sizing_tiers": None,
                }
            )
        except ValueError:
            logger.warning(
                "Card #%d cannot be re-priced: its recorded evaluation is unavailable or invalid",
                signal_id,
                exc_info=True,
                extra={"event": "card_reprice_unavailable", "signal_id": signal_id},
            )
            return None, "Missed: this card cannot be re-priced (its original evaluation is unavailable)."

        old_provenance = sig.get("decision_provenance")
        old_provenance = dict(old_provenance) if isinstance(old_provenance, dict) else {}
        first_issued_at = old_provenance.get("first_issued_at") or issued_at.isoformat()
        provenance = {
            # Carries valid_until, rank, probe tag and the rest unchanged; never the auto-entry marker: a
            # re-priced card is an ordinary tap card.
            **{key: value for key, value in old_provenance.items() if key != AUTO_ENTRY_KEY},
            "reprices": signal_id,
            "first_issued_at": first_issued_at,
            "tap_latency_seconds": round(assessment.age_seconds, 3),
            "r_consumed": assessment.r_consumed,
        }
        valid_until = old_provenance.get("valid_until")
        notification = {
            "eval_res": rebuilt.model_dump(mode="json"),
            "strategy": sig["strategy"],
            "regime_summary": getattr(regime, "summary_text", None),
            "probe_risk_cap": self.config.alpha_pipeline.probe_risk_dollars
            if old_provenance.get(PAPER_PROBE_TAG)
            else None,
            **({"valid_until": valid_until} if valid_until else {}),
            # The original card's evidence, unchanged (it is decision-time evidence, not re-looked-up).
            **({"card_evidence": old_provenance["card_evidence"]} if old_provenance.get("card_evidence") else {}),
            # The original card's book-sizing decision, unchanged (decision-time evidence, like the above).
            "book_sizing": old_provenance.get("book_sizing"),
            **({"entry_session_bound": True} if old_provenance.get(NATIVE_ENTRY_LIFETIME_KEY) else {}),
            "reprices": signal_id,
            "first_issued_at": first_issued_at,
        }
        fields = {
            "notification": notification,
            "decision_provenance": provenance,
            "contract": sig["contract"],
            "strategy": sig["strategy"],
            "timeframe": sig.get("timeframe"),
            "direction": sig["direction"],
            "entry_price": price,
            "stop_loss": stop,
            "take_profit": target,
            "risk_dollars": risk_dollars,
            "reward_dollars": reward_dollars,
            "notional_value": notional_value,
            "raw_response": rebuilt.model_dump_json(),
            "status": SignalStatus.PENDING,
            "asset_class": asset_class,
            "quantity": quantity,
            "alpha_version": sig.get("alpha_version"),
            "alpha_policy": sig.get("alpha_policy"),
        }
        return fields, ""

    def _capped_replacement_quantity(
        self, quantity: float, *, price: float, stop: float, multiplier: float, asset_class: str, regime: Any
    ) -> float:
        """Apply the per-trade caps, so a replacement never offers a size the tap-time regime gate refuses.

        The quantity cap (shares/contracts), the per-trade notional cap and the per-trade risk
        budget cap the size; whole units except crypto. The budget is the regime gate's:
        ``agentic_trader.risk.per_trade_risk_budget`` on configured cash with the regime
        multiplier clamped to [0.10, 1.0] (a non-finite multiplier raises ``ValueError``).
        Account-state limits (observed equity, drawdown, aggregate exposure, positions) stay
        admission's job.
        """
        limits = RiskLimits.from_config(self.config)
        is_futures = asset_class.upper() == AssetClass.FUTURES
        caps = [quantity, float(limits.max_contracts_per_trade if is_futures else limits.max_shares_per_trade)]
        unit_notional = price * multiplier
        if unit_notional > 0:
            caps.append(limits.max_trade_notional_cap / unit_notional)
        unit_risk = abs(price - stop) * multiplier
        if unit_risk > 0:
            budget = per_trade_risk_budget(
                limits, equity=None, drawdown_pct=0.0, macro_multiplier=regime.risk_multiplier
            )
            caps.append(budget.dollars / unit_risk)
        capped = max(min(caps), 0.0)
        if asset_class.upper() != AssetClass.CRYPTO:
            capped = float(math.floor(capped + 1e-9))
        return capped

    async def _assess_card_tap(
        self,
        sig: dict[str, Any],
        request: OrderRequest,
        *,
        ticker: str,
        asset_class: str,
        multiplier: float,
        tick_size: float,
        trigger: EntryTrigger = EntryTrigger.TAP,
    ) -> ExecutionReply | None:
        """Re-judge a PENDING card at tap time; None means ``EXECUTE`` (continue into authorization).

        It never authorizes: ``EXECUTE`` falls through to the unchanged entry path with the
        original bracket. ``REPRICE`` records a *new* card needing a fresh tap (the approved
        bracket is immutable); ``MISSED``/``EXPIRED`` expire the card. Every tap-time read
        shares one ``TAP_CHECK_TIMEOUT_SECONDS`` bound; a read failure or timeout refuses the
        tap retryably and leaves the card PENDING.

        A versioned alpha card (``alpha_version``/``alpha_policy``) is never re-priced: its
        immutable execution policy owns the entry limit and bracket, so a REPRICE outcome
        executes the original bracket instead and admission's age/drift/policy checks decide.
        """
        signal_id = int(sig["id"])
        contract = sig["contract"]
        tapped_at = datetime.now(UTC)
        issued_at = datetime.fromisoformat(sig["timestamp"]).replace(tzinfo=UTC)
        policy_locked = bool(sig.get("alpha_version") or sig.get("alpha_policy"))
        price: float | None = None

        async def refuse(reply_text: str, reason: str) -> ExecutionReply:
            # Journaled like any assessment, so tap-time read-failure rates are measurable.
            unavailable = CardAssessment(
                CardOutcome.UNAVAILABLE, reason, None, (tapped_at - issued_at).total_seconds(), price
            )
            await self._journal_card_tap(
                signal_id, unavailable, tapped_at, applied=False, policy_locked=policy_locked, trigger=trigger
            )
            return ExecutionReply(False, reply_text, retryable=True)

        checks_unavailable = "⚠️ Checks unavailable; try again shortly."
        try:
            async with asyncio.timeout(TAP_CHECK_TIMEOUT_SECONDS):
                price = await self._tap_price(ticker, tick_size)
                if price is None:
                    return await refuse("⚠️ Current price unavailable; try again shortly.", "Current price unavailable.")
                info = await self.session_provider.get_session_info(contract)
                # The cached regime: admission force-refreshes it before any submission.
                regime = await self.regime_detector.get_regime()
                gate_reason = await self._tap_gate_reason(request, sig, regime, asset_class=asset_class, now=tapped_at)
        except TimeoutError:
            logger.warning(
                "Tap-time checks for card #%d exceeded %.0fs; card left PENDING",
                signal_id,
                TAP_CHECK_TIMEOUT_SECONDS,
                extra={"event": "card_tap_checks_timeout", "signal_id": signal_id},
            )
            return await refuse(checks_unavailable, f"Tap-time checks timed out after {TAP_CHECK_TIMEOUT_SECONDS:g}s.")
        except Exception as exc:
            logger.warning(
                "Tap-time session or gate check failed for card #%d; card left PENDING",
                signal_id,
                exc_info=True,
                extra={"event": "card_tap_checks_failed", "signal_id": signal_id},
            )
            return await refuse(checks_unavailable, f"Tap-time checks failed: {type(exc).__name__}.")

        valid_until = valid_until_from_provenance(sig.get("decision_provenance"))
        assert price is not None  # a missing price returned above
        assert request.entry_price is not None and request.stop_loss is not None and request.take_profit is not None
        limits = RiskLimits.from_config(self.config)
        raw_provenance = sig.get("decision_provenance")
        provenance = raw_provenance if isinstance(raw_provenance, dict) else {}
        validity = effective_validity(
            self.config.card_policy.validity,
            asset_class=asset_class,
            policy_locked=policy_locked,
            probe=bool(provenance.get(PAPER_PROBE_TAG)),
            drift=any(provenance.get(source.provenance_key) is not None for source in self.catalog_sources),
        )
        assessment = assess_card(
            direction=request.direction,
            entry=request.entry_price,
            stop=request.stop_loss,
            target=request.take_profit,
            issued_at=issued_at,
            valid_until=valid_until,
            now=tapped_at,
            price=price,
            session_open=entry_session_open(info.is_open, info.is_rth, limits.enforce_rth) is None,
            gate_reason=gate_reason,
            min_reward_risk=required_reward_risk(limits, regime.min_rr_threshold),
            policy=self.config.execution.card_freshness,
            validity=validity,
        )
        if assessment.outcome == CardOutcome.WAITING:
            # Nothing changes: the card stays PENDING and the button is restored for a later tap.
            await self._journal_card_tap(
                signal_id, assessment, tapped_at, applied=False, policy_locked=policy_locked, trigger=trigger
            )
            return ExecutionReply(
                False, f"⏳ {html.escape(assessment.reason)} {self._next_open_sentence(info)}", retryable=True
            )
        replacement: dict[str, Any] | None = None
        if assessment.outcome == CardOutcome.REPRICE and policy_locked:
            assessment = dataclass_replace(
                assessment,
                outcome=CardOutcome.EXECUTE,
                reason=f"Versioned alpha card keeps its original bracket; {assessment.reason}",
            )
        elif assessment.outcome == CardOutcome.REPRICE:
            replacement, missed_reason = await self._replacement_card(
                sig,
                assessment,
                price=price,
                base_quantity=request.quantity,
                asset_class=asset_class,
                multiplier=multiplier,
                issued_at=issued_at,
                regime=regime,
            )
            if replacement is None:
                assessment = dataclass_replace(assessment, outcome=CardOutcome.MISSED, reason=missed_reason)

        async def journal(applied: bool, new_signal_id: int | None = None) -> None:
            await self._journal_card_tap(
                signal_id,
                assessment,
                tapped_at,
                applied=applied,
                policy_locked=policy_locked,
                new_signal_id=new_signal_id,
                trigger=trigger,
            )

        if assessment.outcome == CardOutcome.EXECUTE:
            await journal(True)
            return None
        if replacement is not None:
            new_id = await self.db.replace_signal(signal_id, **replacement)
            await journal(new_id is not None, new_id)
            if new_id is None:
                return await self._current_status_reply(signal_id)
            minutes = round(assessment.age_seconds / 60)
            return ExecutionReply(
                False,
                f"🔄 Card #{signal_id} was {minutes} min old ({assessment.r_consumed or 0.0:+.2f}R since). "
                f"A re-priced card #{new_id} was sent; review it and tap again to trade.",
            )
        expired = await self.db.expire_signal(signal_id)
        await journal(expired)
        if not expired:
            return await self._current_status_reply(signal_id)
        text = f"⌛ {html.escape(assessment.reason)}"
        if assessment.outcome == CardOutcome.EXPIRED:
            text += f"\n{self._next_open_text(info)}"
        # A re-evaluation scans configured contracts only; a dynamic name returns with a
        # later suggestion scan if it is still in play.
        return ExecutionReply(False, text, offer_reevaluate=contract in self.config.contracts)

    async def reevaluate_signal(self, signal_id: int) -> ExecutionReply:
        """Operator re-evaluation of an expired card: a fresh single-contract scan, never the old levels.

        Validates synchronously (the card is EXPIRED, its contract is configured -- a
        dynamic suggestion-universe name is not, and a restricted scan never adds it --
        no live card exists for its contract, and ``agentic_trader.risk.entry_session_open``
        allows entries in its current session), then atomically claims the card's single
        re-evaluation, so a redelivered callback, double tap or CLI call schedules nothing
        more. The scan runs in the background so the serialized Telegram handler returns at
        once; it uses the NONE budget (an explicit operator request) and exempts only this
        card's exact setup from the recent-duplicate rule. A fresh card is its own result;
        otherwise the result is queued through the durable outbox. Refusals that take no
        claim (shutdown begun, session closed or unavailable) are ``retryable``, so Telegram
        restores the Re-evaluate button instead of leaving the card with none.
        """
        if self._shutdown_event.is_set():
            # Before the claim, so the card can still be re-evaluated after the restart.
            return ExecutionReply(False, SHUTTING_DOWN_TEXT, retryable=True)
        sig = await self.db.get_signal_by_id(signal_id)
        if not sig:
            return ExecutionReply(False, f"❌ Signal #{signal_id} not found in database.")
        if sig["status"] != SignalStatus.EXPIRED:
            return ExecutionReply(False, f"Signal #{signal_id} is {sig['status']}; nothing to re-evaluate.")
        contract = sig["contract"]
        if contract not in self.config.contracts:
            return ExecutionReply(
                False,
                f"{html.escape(contract)} is not a configured contract (a dynamic suggestion-universe name); "
                "re-evaluate covers configured contracts only. A later suggestion scan considers it again "
                f"if it is still in play, or /scan {html.escape(contract)} scans it now.",
            )
        if (live := await self.db.live_signal_id(contract)) is not None:
            return ExecutionReply(False, f"A live card for {html.escape(contract)} already exists (#{live}).")
        try:
            async with asyncio.timeout(TAP_CHECK_TIMEOUT_SECONDS):
                info = await self.session_provider.get_session_info(contract)
        except Exception:
            logger.warning(
                "Session unavailable for re-evaluation of card #%d",
                signal_id,
                exc_info=True,
                extra={"event": "card_reevaluate_session_failed", "signal_id": signal_id},
            )
            # Retryable (like closed below): no claim was taken, so Telegram restores the button.
            return ExecutionReply(False, "⚠️ Market session unavailable; try again shortly.", retryable=True)
        if entry_session_open(info.is_open, info.is_rth, RiskLimits.from_config(self.config).enforce_rth):
            return ExecutionReply(False, f"Market closed; {self._next_open_text(info)}", retryable=True)
        setup = (contract, sig["strategy"], sig.get("timeframe"), sig.get("alpha_version"))
        claimed = await self.db.workflows.claim_card_reevaluation(
            signal_id,
            {
                "signal_id": signal_id,
                "setup": list(setup),
                "requested_at": datetime.now(UTC).isoformat(),
            },
        )
        if not claimed:
            return ExecutionReply(False, f"Re-evaluation of #{signal_id} already requested.")
        name = html.escape(contract)
        self._start_background_scan(
            self._run_background_scan(
                contract,
                notice_key=f"reevaluate/{signal_id}",
                busy_text=(
                    f"Re-evaluation of #{signal_id} ({name}) did not run: another scan held the scanner. "
                    "This card cannot be re-evaluated again; the next scheduled suggestion scan will "
                    "consider the contract once its duplicate window ends."
                ),
                failure_text=(
                    f"Re-evaluation of #{signal_id} ({name}) failed; see logs. Scheduled scans still cover {name}."
                ),
                log_extra={"event": "card_reevaluate_failed", "signal_id": signal_id, "contract": contract},
                dedup_exempt_setups=frozenset({setup}),
            ),
            name=f"reevaluate-card-{signal_id}",
        )
        return ExecutionReply(True, f"🔄 Re-evaluating {name}… a fresh card or a result message will follow.")

    async def request_symbol_scan(self, symbol: str) -> ExecutionReply:
        """Operator ``/scan SYMBOL``: one background scan of one configured contract or US equity.

        Only cheap checks run in the serialized Telegram handler, as for
        ``reevaluate_signal``: no scan of the name already in flight, no live card for it,
        the dynamic universe enabled for an unconfigured symbol, and entries allowed in its
        current session by ``agentic_trader.risk.entry_session_open`` (one bounded read).
        Everything else runs in the background task: for an
        unconfigured symbol, the dynamic universe's asset/instrument filters and the
        latest journaled liquidity reference, whose refusals are outbox messages. A
        configured contract is scanned alone under the NONE budget with the
        recent-duplicate rule intact; an unconfigured equity is scanned as one dynamic
        name with source ``operator`` (see ``run_scan``). Halt, macro lockout, earnings
        blackout and every evaluator gate apply unchanged inside ``run_scan``. A fresh
        card is its own result; otherwise one outbox message follows.
        """
        if self._shutdown_event.is_set():
            return ExecutionReply(False, SHUTTING_DOWN_TEXT)
        requested = symbol.strip().upper()
        contract = next(
            (key for key in self.config.contracts if requested in (key.upper(), key.strip("/").upper())),
            None,
        )
        target = contract or requested
        name = html.escape(target)
        task_name = f"symbol-scan-{target}"
        if any(task.get_name() == task_name for task in self.background_scan_tasks):
            return ExecutionReply(False, f"A scan of {name} is already running.")
        if (live := await self.db.live_signal_id(target)) is not None:
            return ExecutionReply(False, f"A live card for {name} already exists (#{live}).")
        if contract is None and not self.config.universe.dynamic.enabled:
            # The WS3 kill switch, checked explicitly even when a source was injected.
            return ExecutionReply(
                False, f"Cannot scan {name}: unconfigured symbols need the dynamic universe, which is disabled."
            )
        try:
            async with asyncio.timeout(TAP_CHECK_TIMEOUT_SECONDS):
                # An unconfigured plain ticker routes to the equity calendar.
                info = await self.session_provider.get_session_info(target)
        except Exception:
            logger.warning(
                "Session unavailable for a symbol scan of %s",
                target,
                exc_info=True,
                extra={"event": "operator_symbol_scan_session_failed", "symbol": target},
            )
            return ExecutionReply(False, "⚠️ Market session unavailable; try again shortly.")
        if entry_session_open(info.is_open, info.is_rth, RiskLimits.from_config(self.config).enforce_rth):
            return ExecutionReply(False, f"Market closed; {self._next_open_text(info)}")
        logger.info(
            "Operator symbol scan requested for %s",
            target,
            extra={"event": "operator_symbol_scan", "symbol": target, "configured": contract is not None},
        )
        self._start_background_scan(self._run_symbol_scan(target, configured=contract is not None), name=task_name)
        return ExecutionReply(True, f"🔍 Scanning {name}… a card or a result message will follow.")

    async def _run_symbol_scan(self, target: str, *, configured: bool) -> None:
        """Background ``/scan SYMBOL``: validate an unconfigured name, then scan; results via the outbox."""
        name = html.escape(target)
        notice_key = f"symbol-scan/{target}"
        failure_text = f"Scan of {name} failed; see logs."
        log_extra = {"event": "operator_symbol_scan_failed", "symbol": target}
        options: dict[str, Any] = {}
        if not configured:
            try:
                operator_or_refusal = await self._operator_dynamic_name(target)
            except Exception:
                logger.exception("Symbol scan validation of %s failed", target, extra=log_extra)
                await self._publish_scan_notice(failure_text, notice_key, target, log_extra)
                return
            if isinstance(operator_or_refusal, str):
                await self._publish_scan_notice(
                    f"Cannot scan {name}: {operator_or_refusal}", notice_key, target, log_extra
                )
                return
            options["operator_dynamic"] = operator_or_refusal
        await self._run_background_scan(
            target,
            notice_key=notice_key,
            busy_text=f"Scan of {name} did not run: scanner busy, try again shortly.",
            failure_text=failure_text,
            log_extra=log_extra,
            **options,
        )

    async def _operator_dynamic_name(self, symbol: str) -> OperatorDynamicName | str:
        """Validate an unconfigured symbol as one dynamic name, or the refusal reason.

        Reuses ``select_dynamic`` for the asset and instrument filters (the asset list is
        bounded by ``DYNAMIC_UNIVERSE_TIMEOUT_SECONDS`` and cached per New York date) and
        the latest journaled suggestion-scan liquidity reference for the liquidity gate.
        Runs in the background task, never in the Telegram handler.
        """
        source = self.dynamic_universe
        try:
            if source is None:
                raise RuntimeError(self._dynamic_universe_error or "dynamic universe source is not configured")
            async with asyncio.timeout(DYNAMIC_UNIVERSE_TIMEOUT_SECONDS):
                assets = await source.assets()
        except Exception:
            logger.warning(
                "Asset lookup unavailable for a symbol scan of %s",
                symbol,
                exc_info=True,
                extra={"event": "operator_symbol_scan_assets_failed", "symbol": symbol},
            )
            return "asset lookup unavailable; try again shortly."
        entry = ScreenerEntry(symbol=symbol, source=OPERATOR_DYNAMIC_SOURCE, rank=0, price=None, percent_change=None)
        selection = select_dynamic([entry], assets, self.config.contracts.keys(), self.config.universe.dynamic)
        if not selection.members:
            code = next(iter(selection.reasons), "")
            return f"{_DYNAMIC_FILTER_PHRASES.get(code, code or 'filtered out')}."
        reference = await self._operator_liquidity_reference()
        if reference is None:
            return (
                "no recent liquidity reference (the scheduled suggestion scan records one); "
                "try after the next suggestion scan."
            )
        return OperatorDynamicName(selection=selection, asset=assets[symbol], reference=reference)

    async def _operator_liquidity_reference(self, now: datetime | None = None) -> StaticReference | None:
        """The newest journaled suggestion-scan liquidity reference usable for this feed, if any.

        A ``dynamic_universe_built`` event qualifies when its threshold is non-null, its
        feed is this desk's scan-bar feed (``market_data.bars_feed``; volume units differ
        between feeds, so a reference journaled on another feed is ignored) and
        its ``built_at`` is within the last ``OPERATOR_REFERENCE_MAX_AGE`` (7 days). The age
        check binds; the ``scan/<ET date>`` streams read (today and the 7 previous New York
        dates) are just the ones that can hold such an event.
        """
        now = now or datetime.now(UTC)
        today = self.session_start_et(now).date()
        streams = [
            f"scan/{(today - timedelta(days=d)).isoformat()}" for d in range(OPERATOR_REFERENCE_MAX_AGE.days + 1)
        ]
        feed = self.config.market_data.bars_feed
        for event in await self.db.workflows.recent_events(EventKind.DYNAMIC_UNIVERSE_BUILT, streams=streams):
            payload = event["payload"]
            if payload.get("threshold") is None or payload.get("feed") != feed:
                continue
            try:
                built_at = datetime.fromisoformat(payload["built_at"])
                block = payload["reference"]
                reference = StaticReference(
                    percentile=float(block["percentile"]), names=int(block["names"]), value=float(block["value"])
                )
            except KeyError, TypeError, ValueError:
                continue
            if built_at.tzinfo is None or not timedelta(0) <= now - built_at <= OPERATOR_REFERENCE_MAX_AGE:
                continue
            return reference
        return None

    async def expire_stale_cards(self) -> None:
        """Sweep untapped ``PENDING`` cards whose session has ended and strike their buttons.

        Runs on a fixed interval regardless of halt state -- expiring an untapped card adds
        no risk and releases none, so it must keep running even while new entries are
        blocked. ``SignalDatabase.expire_stale_signals`` does the actual work atomically
        (expiry plus its ``CARD_EXPIRED`` outbox notification in one transaction); this
        wrapper only supplies ``now``/the configured contract set and never raises into the
        scheduler.
        """
        try:
            expired_ids = await self.db.expire_stale_signals(
                datetime.now(UTC), configured_contracts=self.config.contracts
            )
        except Exception:
            logger.exception("Card expiry sweep failed", extra={"event": "card_expiry_sweep_failed"})
            return
        if expired_ids:
            logger.info(
                "Card expiry sweep expired %d stale card(s)",
                len(expired_ids),
                extra={"event": "cards_expired", "signal_ids": expired_ids},
            )

    async def auto_enter_pending(self, now: datetime | None = None) -> list[AutoEntryAttempt]:
        """Paper auto-entry sweep: one attempt per marked, still-``PENDING`` card of today's New York date.

        Selects from the database (``WorkflowStore.pending_auto_entries``), never from a scan's return
        value, so a scan that raised after recording its cards loses nothing. Each card goes through the
        one entry path a tap uses, ``execute_signal_by_id(id, None, trigger=EntryTrigger.AUTO)``, at its
        default size; its outcome is read from the signal and its entry work item after the call, never
        from the reply, and journaled with its follow-up in one transaction. One attempt per card, no
        retry of any kind. Serialized by ``_auto_entry_lock`` and run outside the scan lock; never
        raises: a failing card is journaled ``refused`` with its exception's type name and the next one runs.
        """
        async with self._auto_entry_lock:
            try:
                today = (now or datetime.now(UTC)).astimezone(ET_TZ).date()
                pending = await self.db.workflows.pending_auto_entries(today)
            except Exception:
                logger.exception("Auto-entry selection failed", extra={"event": "auto_entry_sweep_failed"})
                return []
            attempts: list[AutoEntryAttempt] = []
            for sig in pending:
                signal_id = int(sig["id"])
                if signal_id in self._auto_entry_attempted:
                    continue
                self._auto_entry_attempted.add(signal_id)
                attempts.append(await self._auto_enter_card(sig, now))
            return attempts

    async def _auto_enter_card(self, sig: dict[str, Any], now: datetime | None) -> AutoEntryAttempt:
        """Attempt one selected card and journal it, isolating any exception from the next card.

        An exception's outcome is still read from state (it may come after the entry was queued, so
        the card is entered and gets its button swap), with the exception's type name as the reason;
        only when that re-read fails too is the attempt a plain ``refused``.
        """
        signal_id = int(sig["id"])
        provenance = sig.get("decision_provenance")
        scan_id = provenance.get("scan_id") if isinstance(provenance, dict) else None
        attempted_at = (now or datetime.now(UTC)).astimezone(UTC)
        recard: dict[str, Any] | None
        expired: ExpiredCard | None
        try:
            attempt, recard, expired = await self._auto_entry_attempt(signal_id, scan_id, attempted_at)
        except Exception as exc:
            logger.exception(
                "Auto-entry attempt for card #%d failed",
                signal_id,
                extra={"event": "auto_entry_attempt_failed", "signal_id": signal_id},
            )
            reason = type(exc).__name__
            outcome: AutoEntryOutcome
            try:
                status, work_status, trigger = await self._auto_entry_state(signal_id)
                outcome = outcome_after_call(status, trigger)
            except Exception:
                status, work_status, outcome = str(sig["status"]), None, "refused"
            expiry_kind: ExpiryKind | None = None
            expired = None
            if outcome == "refused" and status == SignalStatus.EXPIRED:
                # Expired before the exception: the card must still stop claiming an entry.
                try:
                    expiry_kind, _, expired = await self._auto_entry_expiry(signal_id, str(sig["contract"]))
                except Exception as follow_up_exc:
                    logger.warning(
                        "Auto-entry expiry follow-up unavailable for card #%d (%s)",
                        signal_id,
                        type(follow_up_exc).__name__,
                        extra={"event": "auto_entry_expiry_follow_up_failed", "signal_id": signal_id},
                    )
            attempt = AutoEntryAttempt(
                signal_id, scan_id, outcome, reason, work_status, status, attempted_at, expiry_kind
            )
            # The store re-cards only a signal still PENDING under its lock.
            refused_pending = outcome == "refused" and status == SignalStatus.PENDING
            recard = {"auto_entry": "refused", "auto_refusal": reason} if refused_pending else None
        logger.info(
            "Auto-entry card #%d: %s (%s)",
            signal_id,
            attempt.outcome,
            attempt.reason,
            extra={"event": EventKind.AUTO_ENTRY_ATTEMPTED, **attempt.payload()},
        )
        try:
            await self.db.workflows.record_auto_entry_attempt(
                attempt, recard=recard, entered=attempt.outcome == "entered", expired=expired
            )
        except Exception:
            logger.exception(
                "Auto-entry attempt journal failed for card #%d",
                signal_id,
                extra={"event": "auto_entry_journal_failed", "signal_id": signal_id},
            )
        return attempt

    async def _auto_entry_attempt(
        self, signal_id: int, scan_id: str | None, attempted_at: datetime
    ) -> tuple[AutoEntryAttempt, dict[str, Any] | None, ExpiredCard | None]:
        """The attempt, its re-card fields and its expiry follow-up (None: none), per the design's outcome table.

        Only a refusal that leaves the card ``PENDING`` re-cards it; a ``FAILED`` card keeps its immediate
        rejection notice; an ``EXPIRED`` one (``MISSED``/``EXPIRED``, or ``REPRICE`` with its replacement card)
        gets the expiry strike and one "not placed" notice, so it never keeps saying it was entered.
        """

        def attempt(
            outcome: AutoEntryOutcome,
            reason: str | None,
            status: str,
            work_status: str | None = None,
            expiry_kind: ExpiryKind | None = None,
        ) -> AutoEntryAttempt:
            return AutoEntryAttempt(signal_id, scan_id, outcome, reason, work_status, status, attempted_at, expiry_kind)

        # Read immediately before the call: a card dismissed (or tapped) since selection keeps its veto.
        sig = await self.db.get_signal_by_id(signal_id)
        if sig is None or sig["status"] != SignalStatus.PENDING:
            status, work_status, _ = await self._auto_entry_state(signal_id)
            return attempt("skipped_not_pending", None, status, work_status), None, None
        status = str(sig["status"])
        issued_at = datetime.fromisoformat(sig["timestamp"]).replace(tzinfo=UTC)
        if (attempted_at - issued_at).total_seconds() > self.config.execution.card_freshness.fresh_seconds:
            # Too late to place: the card is re-sent as a tap card, so none is left saying "no tap needed".
            recard = {"auto_entry": "abandoned", "auto_refusal": ABANDONED_REASON}
            return attempt("abandoned", ABANDONED_REASON, status), recard, None
        if not is_paper_scope(self.db.workflows.scope):
            # Defence in depth: the switch already requires Alpaca paper.
            recard = {"auto_entry": "refused", "auto_refusal": NOT_PAPER_REASON}
            return attempt("refused", NOT_PAPER_REASON, status), recard, None

        reply = await self.execute_signal_by_id(signal_id, None, trigger=EntryTrigger.AUTO)
        status, work_status, trigger = await self._auto_entry_state(signal_id)
        outcome = outcome_after_call(status, trigger)
        if outcome == "skipped_not_pending":
            return attempt(outcome, None, status, work_status), None, None
        if status == SignalStatus.EXPIRED:
            kind, reason, expired = await self._auto_entry_expiry(signal_id, str(sig["contract"]))
            return attempt(outcome, reason, status, work_status, kind), None, expired
        if status == SignalStatus.FAILED:
            # The reply embeds the broker's or an exception's text; the journal and digest carry a fixed phrase.
            return attempt(outcome, REJECTED_AT_SUBMISSION_REASON, status, work_status), None, None
        reason = sweep_reason(reply.text) or "no reason given"
        if status == SignalStatus.PENDING:
            recard = {"auto_entry": "refused", "auto_refusal": reason}
            return attempt(outcome, reason, status, work_status), recard, None
        # Entered: the button swap follows.
        return attempt(outcome, reason, status, work_status), None, None

    async def _auto_entry_state(self, signal_id: int) -> tuple[str, str | None, EntryTrigger | None]:
        """The signal's status, its entry work item's status and that item's trigger (None without one)."""
        sig = await self.db.get_signal_by_id(signal_id)
        status = str(sig["status"]) if sig else "missing"
        item_id = (await self.db.workflows.entry_item_ids([signal_id])).get(signal_id)
        item = await self.db.workflows.get_work(item_id) if item_id else None
        if item is None:
            return status, None, None
        return status, str(item.status), await self.db.workflows.entry_trigger(signal_id)

    async def _auto_entry_expiry(self, signal_id: int, contract: str) -> tuple[ExpiryKind, str, ExpiredCard]:
        """Why the sweep's attempt left this card ``EXPIRED``, its journaled reason and its follow-up.

        Read from this attempt's own applied ``card_tap_assessed`` event (``entry_trigger: auto``; the sweep
        makes one per card): a replacement card means ``repriced``; otherwise the desk-authored assessment
        reason, cleaned like any attempt reason. A card another path expired (no applied auto assessment) reads
        ``card expired``. The strike offers Re-evaluate exactly as the card-expiry sweep decides it.
        """
        events = await self.db.workflows.recent_events(EventKind.CARD_TAP_ASSESSED, streams=[f"card/{signal_id}"])
        assessed = next(
            (
                event["payload"]
                for event in events
                if event["payload"].get("entry_trigger") == EntryTrigger.AUTO and event["payload"].get("applied")
            ),
            None,
        )
        reevaluable = contract in self.config.contracts
        new_id = assessed.get("new_signal_id") if assessed else None
        if new_id is not None:
            notice = not_placed_notice(signal_id, contract, REPRICED_REASON, new_signal_id=int(new_id))
            return "repriced", REPRICED_REASON, ExpiredCard(notice, reevaluable)
        reason = (attempt_reason(str(assessed.get("reason") or "")) if assessed else "") or EXPIRED_REASON
        return "expired", reason, ExpiredCard(not_placed_notice(signal_id, contract, reason), reevaluable)

    async def cancel_background_scans(self) -> None:
        """Cancel and await every in-flight background operator scan (daemon shutdown)."""
        tasks = list(self.background_scan_tasks)
        for task in tasks:
            # A re-evaluation's claim is permanent, so say which scan ends unreported.
            logger.warning(
                "Cancelling in-flight background scan %s at shutdown; its operator will get no result",
                task.get_name(),
                extra={"event": "background_scan_cancelled", "task": task.get_name()},
            )
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def _start_background_scan(self, scan: Coroutine[Any, Any, None], *, name: str) -> None:
        """Run one operator scan in the background, strongly referenced until it finishes."""
        task = asyncio.create_task(scan, name=name)
        self.background_scan_tasks.add(task)
        task.add_done_callback(self.background_scan_tasks.discard)

    async def _run_background_scan(
        self,
        contract: str,
        *,
        notice_key: str,
        busy_text: str,
        failure_text: str,
        log_extra: dict[str, Any],
        **scan_options: Any,
    ) -> None:
        """Background single-contract NONE-budget scan; any non-card result goes through the outbox.

        ``scan_options`` are extra ``run_scan`` keywords (a re-evaluation's duplicate
        exemption, a symbol scan's operator dynamic name). A cancellation (daemon
        shutdown) propagates and reports nothing.
        """
        try:
            summary = await self.run_scan(
                symbols=[contract],
                budget=ScanBudget.NONE,
                scan_lock_timeout=REEVALUATE_SCAN_WAIT_SECONDS,
                **scan_options,
            )
        except ScanBusyError:
            text = busy_text
        except Exception:
            logger.exception("Background scan of %s failed", contract, extra=log_extra)
            text = failure_text
        else:
            if summary is not None and summary.get("sent", 0) > 0:
                return  # the fresh card, delivered by the outbox, is the result
            text = self._scan_result_text(contract, summary)
        await self._publish_scan_notice(text, notice_key, contract, log_extra)

    async def _publish_scan_notice(self, text: str, notice_key: str, contract: str, log_extra: dict[str, Any]) -> None:
        """Queue one operator-scan result through the durable outbox; never raises."""
        try:
            await self.outbox.publish_message(text, key=f"{notice_key}/{uuid4().hex}")
        except Exception:
            logger.exception(
                "Background scan result for %s could not be queued",
                contract,
                extra={**log_extra, "event": "background_scan_notice_failed"},
            )

    @staticmethod
    def _scan_result_text(contract: str, summary: dict[str, Any] | None) -> str:
        """A single-name operator scan's result when it recorded no card.

        Such a scan fetches no coverage reference, so the bar-coverage gate never
        excludes its name and no coverage wording appears here. A candidate the LLM
        gate could not evaluate says so by the error's type name ("LLM unavailable
        (Timeout); try again later."), never "No valid setup". A re-evaluation's one
        claim is spent all the same (``claim_card_reevaluation`` is a retained event).
        """
        name = html.escape(contract)
        if summary is None:
            return (
                f"No fresh card for {name}: the scan did not run "
                "(trading halt, closed session, macro lockout or market regime unavailable)."
            )
        if (code := ((summary.get("dynamic") or {}).get("excluded") or {}).get(contract)) is not None:
            # A gated dynamic name never reached strategy scanning.
            return f"{name} was not scanned: {html.escape(_DYNAMIC_EXCLUSION_PHRASES.get(code, code))}."
        runners_up = summary.get("runners_up") or []
        if not runners_up and contract in (summary.get("duplicates") or []):
            # The setup still exists; the recent-duplicate rule suppressed a second card.
            return f"No new card for {name}: a matching setup was already carded within the duplicate window."
        if runners_up and runners_up[0].get("reason") == LIVE_CARD_PENDING:
            # The setup still exists; its earlier card is still live (next_session_close).
            return f"No new card for {name}: a live card for this setup is pending."
        if runners_up and str(runners_up[0].get("reason")).startswith(LLM_UNAVAILABLE_PREFIX):
            # The setup may be valid: the gate could not judge it (``llm_unavailable_reason``: a type name only).
            return f"{html.escape(str(runners_up[0]['reason']))}; try again later."
        text = f"No valid setup for {name} right now"
        detail = None
        if runners_up:
            detail = runners_up[0].get("reason")
        else:
            for key, label in (
                ("fetch_failed", "market data unavailable"),
                ("insufficient", "insufficient market data"),
                ("skipped_closed_session", "session closed"),
                ("skipped_not_executable", "not executable by this broker"),
            ):
                if summary.get(key):
                    detail = label
                    break
        return f"{text}: {html.escape(str(detail))}." if detail else f"{text}."

    async def _entry_macro_check(self, request: OrderRequest, signal: dict[str, Any]) -> str | None:
        """Admission's macro check: force-refreshes the regime before any submission."""
        if reason := await self._macro_lockout_reason(now=datetime.now(UTC)):
            return reason
        regime = await self.regime_detector.get_regime(force_refresh=True)
        return self._regime_gate(request, signal, regime)

    async def _macro_gate(
        self, request: OrderRequest, signal: dict[str, Any], regime: Any, *, now: datetime
    ) -> str | None:
        """The same macro check at the caller's instant against a regime it already holds (tap time: cached)."""
        return await self._macro_lockout_reason(now=now) or self._regime_gate(request, signal, regime)

    async def _macro_lockout_reason(self, *, now: datetime) -> str | None:
        """The ``agentic_trader.risk.macro_lockout`` reason, or None.

        One clock: the union calendar's check at ``now`` finds the tier-1 event whose window
        contains it and the rule judges the same instant and formats the text, so the tap, the
        preflight, the evaluator and the scan show one lockout text, including the closed-policy
        refusal of an unverified static calendar.
        """
        limits = RiskLimits.from_config(self.config)
        check = await self.calendar.check(now, limits.lockout_pre_minutes, limits.lockout_post_minutes)
        rejection = check.lockout_rejection(limits)
        return rejection.reason if rejection is not None else None

    def _regime_gate(self, request: OrderRequest, signal: dict[str, Any], regime: Any) -> str | None:
        """Tap/admission-time regime gate: the shared breakout, reward/risk and per-trade budget rules.

        In order: ``agentic_trader.risk.regime_breakout``; ``reward_risk`` at
        ``required_reward_risk`` (the configured minimum or the regime's, whichever is
        higher); ``per_trade_risk`` against ``per_trade_risk_budget`` on configured cash
        with the regime multiplier. Admission's ``per_trade_risk`` re-checks the same
        formula with observed equity and drawdown. Returns the first rule's reason, or None.
        ``EntryIntent`` and the budget raise ``ValueError`` on a non-finite request number,
        configured multiplier or regime multiplier; the tap reports it as checks
        unavailable and the preflight as admission evidence unavailable.
        """
        if rejection := regime_breakout(signal["strategy"], regime.breakout_allowed):
            return rejection.reason
        assert request.entry_price is not None and request.stop_loss is not None and request.take_profit is not None
        info = self.config.contracts.get(request.symbol)
        intent = EntryIntent(
            symbol=request.symbol,
            direction=str(request.direction),
            asset_class=str(request.asset_class),
            quantity=request.quantity,
            entry=request.entry_price,
            stop=request.stop_loss,
            target=request.take_profit,
            multiplier=info.multiplier if info else 1.0,
        )
        limits = RiskLimits.from_config(self.config)
        if rejection := reward_risk(intent, required_reward_risk(limits, regime.min_rr_threshold)):
            return rejection.reason
        budget = per_trade_risk_budget(limits, equity=None, drawdown_pct=0.0, macro_multiplier=regime.risk_multiplier)
        rejection = per_trade_risk(intent, budget)
        return rejection.reason if rejection else None

    async def run_entries(self) -> None:
        await self.entry_service.recover()
        for _ in range(self.config.execution.worker_batch_size):
            if not await self.entry_service.dispatch_one():
                break

    async def workflow_worker(self) -> None:
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(self._run_worker(HealthComponent.WORKER, self.run_entries))
            tasks.create_task(self._run_worker(HealthComponent.DELIVERY, self.outbox.drain))
            if self.ledger:
                tasks.create_task(
                    self._run_worker(
                        HealthComponent.ACCOUNTING,
                        self.refresh_account_ledger,
                        interval=self.config.accounting.refresh_seconds,
                    )
                )

    async def refresh_account_ledger(self) -> None:
        if self.ledger:
            report = await self.ledger.refresh()
            if not report.ready:
                raise ValueError("; ".join(report.issues))
            if requires_account_risk(self.config):
                await self.ledger.current_risk()

    async def _run_worker(
        self, component: HealthComponent, action: Callable[[], Awaitable[Any]], *, interval: float | None = None
    ) -> None:
        while not self._shutdown_event.is_set():
            try:
                await action()
                await self.readiness.observe(component, True)
            except Exception as exc:
                logger.exception("Durable workflow worker failed")
                with contextlib.suppress(Exception):
                    await self.readiness.observe(component, False, type(exc).__name__)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(
                    self._shutdown_event.wait(), interval or self.config.execution.worker_interval_seconds
                )

    async def emergency_panic_halt(self, reason: str = "Manual emergency panic trigger") -> PanicReportView:
        """Institutional emergency kill switch:

        1. Ingress cancellation: cancel all working/resting orders at broker exchange.
        2. Egress liquidation: flatten all active open positions at market.
        3. Persistent circuit breaker: engage database and in-memory trading halt.
        4. Dispatch high-visibility alert cards and record metrics.
        """
        logger.warning(
            "EMERGENCY PANIC TRIGGERED: Cancelling all orders, liquidating positions, engaging halt. Reason: %s",
            reason,
            extra={"event": "emergency_panic_triggered", "reason": reason},
        )
        self.is_halted = True
        self.halt_reason = reason
        await self.db.set_state(SystemStateKey.TRADING_HALTED, "true")
        await self.db.set_state(SystemStateKey.TRADING_HALT_REASON, reason)
        # 1. Ingress cancellation
        cancelled_orders_count = 0
        try:
            cancelled_orders_count = await self.broker.cancel_all_orders()
        except Exception:
            logger.exception("Error cancelling orders during emergency panic")

        # 2. Egress liquidation
        active_positions = await self.db.get_active_positions()
        liquidated_count = 0
        total_realized_pnl = 0.0
        closed_positions_details: list[dict[str, Any]] = []

        for pos in active_positions:
            if self.broker.authoritative_positions:
                await self.close_position_manual(pos["id"], allow_queued=True)
                confirmed = await self.db.get_signal_by_id(pos["id"])
                if confirmed and confirmed["status"] in (SignalStatus.CLOSED_WIN, SignalStatus.CLOSED_LOSS):
                    liquidated_count += 1
                    total_realized_pnl += float(confirmed["realized_pnl"] or 0)
                    closed_positions_details.append(confirmed)
                continue
            sig_id = pos["id"]
            contract = pos["contract"]
            direction = pos["direction"].upper()
            qty = float(pos.get("quantity") or 1.0)
            entry = float(pos["entry_price"])

            contract_info = self.config.contracts.get(contract)
            ticker = (
                contract_info.ticker
                if contract_info
                else (f"{contract.strip('/').upper()}=F" if contract.startswith("/") else contract)
            )
            multiplier = contract_info.multiplier if contract_info else (1.0 if not contract.startswith("/") else 5.0)

            final_exit = entry
            try:
                q = await asyncio.to_thread(self.data_fetcher.fetch_latest_price, ticker)
                if q and q > 0:
                    final_exit = q
            except Exception:
                final_exit = entry

            pnl_pts = (final_exit - entry) if direction in (Direction.LONG, "BUY") else (entry - final_exit)
            realized_pnl = round(pnl_pts * multiplier * qty, 2)
            total_realized_pnl += realized_pnl

            try:
                await self.broker.close_position(
                    contract=contract,
                    symbol=contract,
                    exit_reason=ExitReason.EMERGENCY_EXIT,
                    exit_price=final_exit,
                    quantity=qty,
                )
            except Exception as broker_err:
                logger.warning("Broker close_position exception during panic for %s: %s", contract, broker_err)

            status = SignalStatus.CLOSED_WIN if realized_pnl >= 0 else SignalStatus.CLOSED_LOSS
            await self.db.close_position(
                signal_id=sig_id,
                exit_price=final_exit,
                exit_reason=ExitReason.EMERGENCY_EXIT,
                realized_pnl=realized_pnl,
                status=status,
            )
            liquidated_count += 1
            closed_positions_details.append(
                {
                    "id": sig_id,
                    "contract": contract,
                    "direction": direction,
                    "quantity": qty,
                    "entry_price": entry,
                    "exit_price": final_exit,
                    "realized_pnl": realized_pnl,
                }
            )

        # 3. Persistent circuit breaker
        self.is_halted = True
        self.halt_reason = reason
        await self.db.set_state(SystemStateKey.TRADING_HALTED, "true")
        await self.db.set_state(SystemStateKey.TRADING_HALT_REASON, reason)

        # 4. Metrics & telemetry
        if self.metrics:
            self.metrics.inc_counter(
                "copilot_kill_switch_triggered_total",
                help_text="Total number of emergency panic kill switch activations",
            )
            self.metrics.set_gauge(
                "copilot_trading_halted",
                1.0,
                help_text="1 if trading is halted by emergency kill switch, 0 otherwise",
            )

        view = PanicReportView(
            cancelled_orders_count=cancelled_orders_count,
            liquidated_positions_count=liquidated_count,
            total_realized_pnl=round(total_realized_pnl, 2),
            is_halted=True,
            halt_reason=reason,
            closed_positions=closed_positions_details,
            success=True,
        )

        # 5. Telegram notification
        try:
            await self.outbox.publish_message(TelegramHtmlFormatter.format_panic_html(view))
        except Exception as notify_err:
            logger.warning("Failed to send Telegram panic notification: %s", notify_err)

        return view

    async def resume_trading(self) -> dict[str, Any]:
        """Clear emergency halt state and resume normal autonomous operations."""
        await self.entry_service.recover()
        unresolved = await self.db.workflows.list_work(
            WorkKind.ENTRY, statuses=(WorkStatus.SUBMITTING, WorkStatus.UNKNOWN)
        )
        await self.lifetime_service.recover()
        cancellations = await self.db.workflows.list_work(
            WorkKind.ENTRY_CANCEL, statuses=(WorkStatus.SUBMITTING, WorkStatus.UNKNOWN)
        )
        if (
            unresolved
            or cancellations
            or await self.db.workflows.legacy_claims()
            or await self.lifetime_service.resume_blockers()
        ):
            return {
                "success": False,
                "is_halted": True,
                "message": "Unconfirmed broker entry or cancellation remains; inspect execution journal before resuming.",
            }
        logger.info("Resuming trading operations from emergency halt...")
        self.is_halted = False
        self.halt_reason = None
        await self.db.set_state(SystemStateKey.TRADING_HALTED, "false")
        await self.db.set_state(SystemStateKey.TRADING_HALT_REASON, "")
        if self.metrics:
            self.metrics.set_gauge(
                "copilot_trading_halted",
                0.0,
                help_text="1 if trading is halted by emergency kill switch, 0 otherwise",
            )
        msg = (
            "🟢 <b>TRADING HALT CLEARED / OPERATIONS RESUMED</b>\n\n"
            "• <b>Status:</b> Active 🟢\n"
            "• <b>Action:</b> Universe scanning and order execution unblocked.\n"
            "• <b>Safety:</b> Standard portfolio risk limits, macro lockouts &amp; session filters remain in effect."
        )
        try:
            await self.outbox.publish_message(msg)
        except Exception as notify_err:
            logger.warning("Failed to send Telegram resume notification: %s", notify_err)

        return {
            "success": True,
            "is_halted": False,
            "message": "Trading operations successfully resumed. Market scans and signal executions are unblocked.",
        }

    async def get_status_report(self) -> PortfolioStatusReport:
        """Construct a decoupled PortfolioStatusReport DTO."""
        current_exposure = await self.db.get_active_notional_exposure()
        active_count = await self.db.get_active_contract_count()
        eff_leverage = current_exposure / self.config.portfolio.cash if self.config.portfolio.cash > 0 else 0.0
        macro_summary = (
            await self.calendar.check(
                datetime.now(UTC),
                self.config.risk.lockout_pre_event_minutes,
                self.config.risk.lockout_post_event_minutes,
            )
        ).prompt_text()
        regime = await self.regime_detector.get_regime()
        signals = await self.db.get_recent_signals(limit=10)

        return PortfolioStatusReport(
            cash_base=self.config.portfolio.cash,
            max_notional=self.config.portfolio.max_notional_exposure,
            current_exposure=current_exposure,
            effective_leverage=eff_leverage,
            active_contract_count=active_count,
            telegram_configured=self.notifier.is_configured(),
            llm_model=self.config.llm_model,
            execution_mode=self.config.execution_mode.upper(),
            macro_summary=macro_summary,
            vix_value=regime.vix,
            vix_regime=regime.vix_regime.value,
            tnx_value=regime.tnx,
            dxy_value=regime.dxy,
            breakout_allowed=regime.breakout_allowed,
            recent_signals=signals,
            auto_entry=auto_entry_status_line(self.config),
        )

    async def show_status(self) -> None:
        """Display portfolio and risk status in terminal."""
        report = await self.get_status_report()
        print(TerminalFormatter.format_status_dashboard(report))

    async def get_status_text_html(self) -> str:
        """Format HTML status message for Telegram /status."""
        report = await self.get_status_report()
        return TelegramHtmlFormatter.format_status_html(report)

    @staticmethod
    def _is_suggestion_scan(summary: dict[str, Any]) -> bool:
        """A scheduled suggestion scan's summary (``make_suggestion_scan``), completed or gated."""
        return summary.get("trigger") == ScanTrigger.SUGGESTION_SCAN

    async def run_release_exit(self, now: datetime | None = None) -> RunStatus:
        """One release-exit tick (the daemon's five-minute job); it never raises into the scheduler."""
        return await self.release_exit.run(now)

    async def publish_auto_entry_digest(self, now: datetime | None = None) -> bool:
        """Queue today's paper auto-entry digest once, from regular close + 15 minutes; True when queued.

        Due on a trading day only, at the New York close of the broker calendar the lifetime service
        reads (an early close is due at 13:15). A calendar failure, a non-trading day, a session with no
        marked card, or a digest already queued returns False; nothing raises into the scheduler.
        """
        current = (now or datetime.now(UTC)).astimezone(ET_TZ)
        et_date = current.date()
        try:
            if await self.db.workflows.auto_entry_digest_queued(et_date):
                return False
            calendar = self.lifetime_service.calendar
            if calendar is None:
                logger.debug("Auto-entry digest skipped: no session calendar", extra={"event": "auto_entry_digest"})
                return False
            try:
                day = await calendar.get_trading_day(et_date)
            except Exception as exc:
                if et_date not in self._digest_calendar_warned:
                    self._digest_calendar_warned.add(et_date)
                    logger.warning(
                        "Auto-entry digest calendar unavailable (%s); retrying every run",
                        type(exc).__name__,
                        extra={"event": "auto_entry_digest_calendar_unavailable"},
                    )
                return False
            if not day.is_trading_day or day.close_time is None:
                logger.debug("Auto-entry digest skipped: not a trading day", extra={"event": "auto_entry_digest"})
                return False
            if current < datetime.combine(day.date, day.close_time, tzinfo=ET_TZ) + AUTO_ENTRY_DIGEST_DELAY:
                return False
            rows = await self.db.workflows.auto_entry_digest_rows(et_date)
            if not rows:
                return False
            return await self.db.workflows.queue_auto_entry_digest(
                et_date, format_auto_entry_digest(rows, et_date=et_date)
            )
        except Exception:
            logger.exception("Auto-entry digest failed", extra={"event": "auto_entry_digest_failed"})
            return False

    async def publish_weekly_scorecard(self, now: datetime | None = None) -> bool:
        """Queue the weekly lane scorecard once per ISO week (the daemon's 15-minute job); True when queued.

        Due from ``scorecard.due_weekday`` / ``due_time_et`` New York time and for ``SCORECARD_CATCH_UP`` after
        it, so a daemon down at the due time publishes the missed week on its next tick, a restart after a publish
        sends nothing (the key exists) and a restart late in the week sends nothing. A scan in flight or inside its window (as for the card-stats worker), a key already queued or a not-yet-due
        week returns False; a failure logs only its type name, returns False and retries on the next tick.
        Nothing raises into the scheduler.
        """
        settings = self.config.scorecard
        if not settings.enabled:
            return False
        current = now or datetime.now(UTC)
        try:
            due = scorecard_due(current, weekday=settings.due_weekday, time_et=settings.due_time_et)
            if due is None:
                return False
            key = scorecard_key(due)
            if await self.db.workflows.notification_queued(key):
                return False
            if self.scan_running:
                logger.debug("Weekly scorecard deferred: a scan is running", extra={"event": "weekly_scorecard"})
                return False
            if in_scan_window(current.astimezone(ET_TZ), self.config.scheduler.suggestion_scan_times_et):
                logger.debug("Weekly scorecard deferred: a scan window", extra={"event": "weekly_scorecard"})
                return False
            card = await build_scorecard(
                self.db,
                self.config,
                now=current,
                activity_days=settings.activity_days,
                record_days=settings.record_days,
            )
            return await self.db.workflows.queue_weekly_scorecard(
                key,
                format_scorecard(card),
                {"due": due.isoformat(), "window_start": card.window_start.isoformat()},
            )
        except Exception as exc:
            # The type name only: a provider's message can name a host or an account.
            logger.warning(
                "Weekly scorecard failed (%s); retrying next tick",
                type(exc).__name__,
                extra={"event": "weekly_scorecard_failed", "error_type": type(exc).__name__},
            )
            return False

    async def publish_scan_digest(self, et_date: str | None = None) -> str:
        """Publish exactly one end-of-session digest of this New York date's suggestion scans.

        Scans that attempted the dynamic suggestion universe add one
        "N dynamic names scanned (M excluded)" line of unique names across the session (and
        how many scans found it unavailable); a coverage-excluded dynamic name is counted
        there, not again under "coverage excluded".

        Only summaries with ``trigger == ScanTrigger.SUGGESTION_SCAN`` are aggregated: the swing,
        intraday and operator scans never count. A suggestion scan the macro lockout or a regime
        failure gated is never counted as a zero-count scan; it is listed as "Skipped: 14:35
        (macro lockout: …)". If none ran, the digest says so; if all were skipped, it says no
        suggestion scans completed and lists them.

        `publish_message` marks the text as formatted HTML. Every interpolated value is
        either one of our own literals, a contract symbol matching ``^[A-Z][A-Z.]{0,5}$``
        (plus an optional leading ``/`` for futures) or an escaped gate reason (it can carry a
        calendar event title).
        """
        et_date = et_date or self.session_start_et().date().isoformat()
        session = [s for s in self._session_scan_stats.get(et_date, []) if self._is_suggestion_scan(s)]
        scans = [s for s in session if s.get("status", ScanStatus.COMPLETED) == ScanStatus.COMPLETED]
        skipped = ", ".join(
            f"{s.get('scheduled_time_et') or 'unscheduled'} ({html.escape(str(s.get('gate_reason')))})"
            for s in session
            if s.get("status", ScanStatus.COMPLETED) != ScanStatus.COMPLETED
        )
        if not session:
            text = f"📋 Scan digest {et_date}: no suggestion scans ran this session."
        elif not scans:
            text = f"📋 Scan digest {et_date}: no suggestion scans completed this session. Skipped: {skipped}."
        else:
            candidates = sum(s.get("candidates", 0) for s in scans)
            sent = sum(s.get("sent", 0) for s in scans)
            scanned = sum(s.get("scanned", 0) for s in scans)
            insufficient = sum(len(s.get("insufficient", [])) for s in scans)
            runners = [r for s in scans for r in s.get("runners_up", [])]
            failed = sorted({c for s in scans for c in s.get("fetch_failed", [])})
            # A coverage-excluded dynamic name is reported once, in the dynamic line below.
            excluded = sorted(
                {
                    c
                    for s in scans
                    for c in s.get("coverage_excluded", [])
                    if c not in (s.get("dynamic") or {}).get("excluded", {})
                }
            )
            durations = ", ".join(f"{s.get('duration_seconds', 0):.0f}s" for s in scans)
            llm_vetoed = sum(s.get("llm_vetoed", 0) for s in scans)
            llm_unavailable = sum(s.get("llm_unavailable", 0) for s in scans)
            # A listed index is scanned every session: counted apart, so it never fills the "top:" slots. Nor
            # does a candidate the LLM could not evaluate: the "LLM unavailable" count below reports it.
            index_excluded = sum(1 for r in runners if r.get("reason") == BROAD_INDEX_REASON)
            actionable = [
                r
                for r in runners
                if r.get("reason") != BROAD_INDEX_REASON and not str(r.get("reason")).startswith(LLM_UNAVAILABLE_PREFIX)
            ]
            top = ", ".join(f"{r['contract']} {r['direction']} ({r['setup_quality']:.2f})" for r in actionable[:5])
            text = (
                f"📋 Scan digest {et_date}: {len(scans)} scan(s), {scanned} scanned, "
                f"{insufficient} insufficient, {candidates} candidates, {sent} card(s) sent, "
                f"{len(runners)} runners-up"
                + (f" — top: {top}" if top else "")
                + (f"; {index_excluded} broad-index ETF(s) excluded" if index_excluded else "")
                + ". "
                f"Fetch failures: {len(failed)}" + (f" ({', '.join(failed[:8])})" if failed else "") + "; "
                f"coverage excluded: {len(excluded)}; scan durations: {durations}. "
                f"LLM vetoes: {llm_vetoed}; LLM unavailable: {llm_unavailable}."
            )
            dynamic = [s["dynamic"] for s in scans if s.get("dynamic")]
            if dynamic:
                # Unique names across the session: one name screened by both scans counts once,
                # and a name excluded in one scan but scanned in another counts as scanned.
                names = {c for d in dynamic for c in d.get("members", [])}
                dropped = {c for d in dynamic for c in d.get("excluded", {})} - names
                unavailable = sum(1 for d in dynamic if not d.get("available"))
                text += f" {len(names)} dynamic names scanned ({len(dropped)} excluded)" + (
                    f"; dynamic universe unavailable in {unavailable} scan(s)." if unavailable else "."
                )
            if skipped:
                text += f" Skipped: {skipped}."
        await self.outbox.publish_message(text, key=f"scan-digest/{et_date}")
        return text

    async def run_scan_summary_html(self) -> str:
        if self._scan_lock.locked():
            # A universe scan takes minutes; queueing /scan behind it would block the
            # Telegram handler and then report counts from the other run.
            return (
                "⏳ <b>Scan Already Running:</b> a universe scan is in flight; "
                "its cards will arrive here. Try /scan again shortly."
            )
        await self.check_halt_state()
        if self.is_halted:
            return (
                f"🛑 <b>Scan Blocked:</b> Emergency trading halt active ({html.escape(str(self.halt_reason))}). "
                "Use /resume to clear."
            )
        summary = await self.run_scan(use_llm=True, dry_run=False)
        if summary is None:
            # A gated scan leaves its reason in the summary; a closed session or an idle universe leaves none.
            reason = self.last_scan_summary.get("gate_reason")
            detail = html.escape(str(reason)) if reason else "no instrument is eligible in the current session"
            return f"⏸️ <b>Scan Did Not Run:</b> {detail}."
        # Every card this scan recorded, native and PEAD drift alike (charged as each is recorded).
        new_alerts = summary["sent"]
        if new_alerts > 0:
            return (
                f"✅ <b>Scan Complete:</b> {new_alerts} new trade setup(s) identified and alert cards dispatched above."
            )
        if runners_up := summary.get("runners_up"):
            # Setups were ranked but every one was refused (a broad-index exclusion, a spent budget, a veto).
            top_reason = html.escape(str(runners_up[0].get("reason")))
            return (
                f"✅ <b>Scan Complete:</b> No card sent: {len(runners_up)} setup(s) ranked, none carded "
                f"(top reason: {top_reason})."
            )
        return (
            "✅ <b>Scan Complete:</b> Evaluated all universe contracts. "
            "No setups met quantitative triggers at current candle."
        )

    async def get_performance_summary_html(self) -> str:
        """Format HTML performance attribution for Telegram /performance."""
        stats = await self.db.get_closed_positions_stats()
        active_exposure = await self.db.get_active_notional_exposure()
        active_count = await self.db.get_active_position_count()
        source_note = "Simulated closed trades; before fees; all recorded history."
        unrealized_text = ""
        if self.broker.authoritative_positions:
            positions = await self.get_positions_report()
            active_count = positions.active_count
            active_exposure = sum(p.entry_price * p.quantity * p.multiplier for p in positions.positions)
            source_note = "Tracked full closes only; broker-confirmed fills, before fees. This subset is not added to account totals."
            if stats.get("unverified_closed_count"):
                source_note += f" {stats['unverified_closed_count']} unverified closes excluded."
            if positions.notes:
                source_note += " " + positions.notes
            unrealized_text = f"• <b>Broker open-position P&amp;L:</b> {positions.total_pnl_str} ({positions.as_of})"
        ledger_report, ledger_reason = await self.ledger.current() if self.ledger else (None, "")
        await self.db.record_audit(
            AuditEventType.PERFORMANCE_REPORT,
            {
                "source": source_note,
                "closed_signal_ids": [t["id"] for t in stats.get("trades", [])],
                "realized_pnl": stats.get("total_pnl"),
                "unrealized": unrealized_text,
                "account_ledger": ledger_report.model_dump(mode="json") if ledger_report else None,
                "account_ledger_unavailable": ledger_reason,
            },
        )
        report = PerformanceSummaryReport(
            account_ledger=ledger_report,
            account_ledger_unavailable=ledger_reason,
            source_note=source_note,
            unrealized_pnl_text=unrealized_text,
            total_pnl=float(stats.get("total_pnl", 0.0)),
            win_rate=float(stats.get("win_rate", 0.0)),
            wins=int(stats.get("wins", 0)),
            losses=int(stats.get("losses", 0)),
            profit_factor=float(stats.get("profit_factor", 0.0)),
            gross_profit=float(stats.get("gross_profit", 0.0)),
            gross_loss=float(stats.get("gross_loss", 0.0)),
            active_count=active_count,
            active_exposure=active_exposure,
            recent_closed_trades=stats.get("trades", []),
        )
        return TelegramHtmlFormatter.format_performance_html(report)

    async def get_macro_summary_html(self) -> str:
        """One macro dashboard using the same combined snapshot as trade evaluation.

        The minimum reward/risk it records and prints is ``agentic_trader.risk.required_reward_risk``,
        the ratio every entry gate applies under this regime. Without VIX (``RegimeUnavailable``) it is
        one plain line naming the missing decision inputs' error types; both ``/macro`` and the macro
        button reply with it.
        """
        try:
            regime = await self.regime_detector.get_regime()
        except RegimeUnavailable as exc:
            return TelegramHtmlFormatter.format_regime_unavailable_html(
                regime_errors_text(regime_unavailable_gate(exc)["errors"])
            )
        required_rr = required_reward_risk(RiskLimits.from_config(self.config), regime.min_rr_threshold)
        await self.db.record_audit(
            AuditEventType.MACRO_REPORT,
            payload={
                "fetched_at": regime.timestamp.isoformat(),
                "vix": regime.vix,
                "volatility_regime": regime.vix_regime.value,
                "breakout_allowed": regime.breakout_allowed,
                "minimum_rr": required_rr,
                "risk_multiplier": regime.risk_multiplier,
                "macro_unavailable_reason": regime.macro_unavailable_reason,
                "observation_dates": regime.macro_report.observation_dates if regime.macro_report else {},
                "regime": regime_journal_block(regime),
            },
        )
        return TelegramHtmlFormatter.format_macro_dashboard_html(regime, required_rr=required_rr)

    async def get_explain_macro_html(self) -> str:
        """Format educational macro tutorial and indicator breakdown for Telegram /explain_macro."""
        evaluation = await self.regime_detector.macro_engine.evaluate()
        if evaluation.report is None:
            return html.escape(
                f"Macro report unavailable: missing decision inputs: {', '.join(evaluation.missing_decision)}"
            )
        explainer = MacroExplainer(config=self.config)
        return await explainer.explain(evaluation.report, format_mode="html")

    async def get_alphas_summary_html(self) -> str:
        """Format the compact registry and forward-evidence summary for Telegram /alphas."""

        snapshot, evidence = await load_forward_evidence(self.alpha_repository)
        probes: list[dict] | None = None
        try:
            probes = await self.alpha_repository.probe_report()
        except Exception:
            logger.exception(
                "Paper-probe forward report failed; rendering dashboard without probe detail",
                extra={"event": "probe_report_failed"},
            )
        return TelegramHtmlFormatter.format_alphas_dashboard_html(snapshot, evidence=evidence, probes=probes)

    async def broadcast_macro_briefing(self) -> None:
        """Broadcast morning macro intelligence card to Telegram."""
        if self.notifier.is_configured():
            try:
                card = await self.get_macro_summary_html()
                await self.outbox.publish_message(card)
                logger.info("Successfully broadcasted morning macro intelligence briefing to Telegram.")
            except Exception as e:
                logger.warning("Failed to broadcast morning macro briefing: %s", e)

    async def run_backtest_summary_html(
        self, symbol: str = DEFAULT_RESEARCH_SYMBOL, lookback: str | None = None
    ) -> str:
        """Run on-demand backtest and format result as Telegram HTML."""
        lookback = lookback or self.config.backtest.lookback
        engine = BacktestEngine(config=self.config)
        res = await asyncio.to_thread(
            engine.run,
            symbols=[symbol],
            strategy_filter="all",
            lookback=lookback,
        )
        if len(res.trades) >= 3:
            res.monte_carlo = await asyncio.to_thread(
                run_monte_carlo_simulation,
                res.trades,
                starting_cash=res.starting_cash,
                n_simulations=self.config.backtest.monte_carlo_simulations,
            )
        return TelegramHtmlFormatter.format_backtest_html(res, symbols=[symbol], lookback=lookback, strategy="all")

    async def run_gex_summary_html(self, symbol: str = DEFAULT_RESEARCH_SYMBOL) -> str:
        profile = await asyncio.to_thread(
            self.options_fetcher.fetch_and_calculate_gex,
            symbol,
            self.config.options.max_expirations,
        )
        return format_gex_telegram(profile)

    async def scan_pairs(
        self,
        pairs: list[tuple[str, str]] | None = None,
        lookback_days: int | None = None,
    ) -> list[PairEvaluation]:
        """Scan cross-asset pairs for cointegration and statistical arbitrage opportunities."""
        return await asyncio.to_thread(
            self.pairs_screener.scan_pairs,
            pairs=pairs,
            lookback_days=lookback_days,
        )

    async def run_pairs_summary_html(self) -> str:
        """Run statistical pairs screener and format as Telegram HTML."""
        results = await self.scan_pairs()
        return format_pairs_telegram(results)

    async def send_test_alert(self):
        """Synthetic diagnostics never create actionable signal records."""
        await self.notifier.send_message("[TEST] Synthetic notification check. No signal or order was created.")
