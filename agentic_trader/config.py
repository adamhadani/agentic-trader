import io
import logging
import os
import re
from collections.abc import Mapping
from datetime import date, time, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal

import yaml
from dotenv import dotenv_values
from pydantic import BaseModel, Field, field_validator, model_validator

from agentic_trader.constants import (
    CRYPTO_SYMBOL_PREFIXES,
    DEFAULT_ACTIVE_STRATEGIES,
    DEFAULT_ACTIVE_STRATEGY,
    DEFAULT_BACKTEST_LOOKBACK,
    DEFAULT_BREAKEVEN_BUFFER_DOLLARS,
    DEFAULT_CONFLICT_RESOLUTION,
    DEFAULT_DATA_MAX_RETRIES,
    DEFAULT_DATA_RETRY_BACKOFF_FACTOR,
    DEFAULT_DATA_TIMEOUT_SECONDS,
    DEFAULT_DB_ECHO,
    DEFAULT_DB_MAX_OVERFLOW,
    DEFAULT_DB_MAX_RETRIES,
    DEFAULT_DB_POOL_RECYCLE,
    DEFAULT_DB_POOL_SIZE,
    DEFAULT_DB_POOL_TIMEOUT,
    DEFAULT_DB_RETRY_DELAY,
    DEFAULT_FALLBACK_PROVIDERS,
    DEFAULT_MIN_WARMUP_BARS,
    DEFAULT_MONTE_CARLO_SIMULATIONS,
    DEFAULT_PORTFOLIO_CASH,
    DEFAULT_POSTGRES_DB_URL,
    DEFAULT_PRIMARY_EQUITIES_PROVIDER,
    DEFAULT_RANDOM_SEED,
    DEFAULT_RISK_FREE_RATE,
    DEFAULT_SESSION_CACHE_TTL_SECONDS,
    DEFAULT_SESSION_CALENDAR_PROVIDER,
    DEFAULT_SESSION_FALLBACK_PROVIDERS,
    DEFAULT_STRATEGY_ALLOCATIONS,
    DEFAULT_STRATEGY_MODE,
    DEFAULT_STREAM_RECONNECT_INITIAL_SECONDS,
    DEFAULT_STREAM_RECONNECT_MAX_SECONDS,
    DEFAULT_TRAIL_ATR_MULTIPLE,
    DEFAULT_TRAIL_STEP_TICKS,
    DEFAULT_TRAIL_TRIGGER_R,
    DEFAULT_TRAILING_STOP_MODE,
    DEFAULT_VIX_COMPRESSED_THRESHOLD,
    DEFAULT_VIX_ELEVATED_THRESHOLD,
    DEFAULT_VIX_EXTREME_THRESHOLD,
    MAX_DAILY_COMPARISONS,
    AssetClass,
    ExecutionMode,
    RuntimeEnvironment,
    SizingMode,
)
from agentic_trader.data.edgar_filings import FilingCategory
from agentic_trader.market.bars import BAR_DURATIONS
from agentic_trader.research.alpha.probe import MAX_PROBE_TERM_DAYS
from agentic_trader.research.alpha.universe import ETF_RESEARCH_UNIVERSE


_logger = logging.getLogger("copilot.config")
WORKSPACE_ROOT = Path(__file__).resolve().parent.parent


def load_envrc(path: str | Path = WORKSPACE_ROOT / ".envrc") -> dict[str, str]:
    """Read simple dotenv assignments without executing shell code or mutating os.environ."""
    source = Path(path)
    if not source.exists():
        return {}
    # .envrc may activate a virtualenv; shell source directives are not settings.
    text = "\n".join(line for line in source.read_text().splitlines() if not re.match(r"^\s*(?:source\s+|\.\s+)", line))
    return {
        key: value
        for key, value in dotenv_values(stream=io.StringIO(text), interpolate=False).items()
        if value is not None
    }


class ContractConfig(BaseModel):
    ticker: str
    name: str
    multiplier: float = 1.0
    tick_size: float = 0.01
    asset_class: AssetClass = AssetClass.FUTURES
    target_risk_dollars: float | None = None

    @field_validator("asset_class", mode="before")
    @classmethod
    def parse_asset_class(cls, v: Any) -> AssetClass:
        if isinstance(v, str):
            v_upper = v.strip().upper()
            if hasattr(AssetClass, v_upper):
                return AssetClass(v_upper)
        if isinstance(v, AssetClass):
            return v
        return AssetClass.FUTURES


InstrumentConfig = ContractConfig


class UniverseEntry(BaseModel):
    symbol: str = Field(pattern=r"^[A-Z][A-Z.]{0,5}$")
    sector: str = Field(default="unknown", pattern=r"^[a-z][a-z0-9_]{0,31}$")


class DynamicUniverseConfig(BaseModel):
    """Deterministic filtering of Alpaca screener output into a scan's dynamic names.

    See docs/superpowers/specs/2026-09-23-dynamic-universe-design.md. When `enabled`
    is False, scheduled suggestion scans are byte-for-byte unchanged.
    """

    enabled: bool = True
    sources: list[Literal["most_actives", "movers"]] = Field(
        default_factory=lambda: ["most_actives", "movers"]  # type: ignore[arg-type]
    )
    most_actives_top: int = Field(default=100, ge=1, le=500)
    movers_top: int = Field(default=50, ge=1, le=500)
    max_candidates: int = Field(default=40, ge=1, le=500)
    max_symbols: int = Field(default=20, ge=1, le=500)
    min_price: float = Field(default=10.0, gt=0)
    # A dynamic name's median 20-session dollar volume must reach this percentile of the
    # static universe equities' own medians, measured in the same scan on the same feed
    # (self-calibrating: IEX volume is a few percent of consolidated volume).
    min_dollar_volume_static_percentile: float = Field(default=0.25, ge=0, le=1)
    # Optional absolute floor in the scan's own feed units; the larger of the two applies.
    min_median_dollar_volume: float = Field(default=0, ge=0)


class UniverseConfig(BaseModel):
    """Named groups of equity/ETF symbols expanded into contracts at load time."""

    groups: dict[str, list[UniverseEntry]] = Field(default_factory=dict)
    max_symbols: int = Field(default=250, ge=1, le=500)
    dynamic: DynamicUniverseConfig = Field(default_factory=DynamicUniverseConfig)

    @model_validator(mode="after")
    def validated(self):
        owner: dict[str, str] = {}
        for group, entries in self.groups.items():
            for entry in entries:
                if entry.symbol in owner:
                    raise ValueError(f"Duplicate universe symbol {entry.symbol} in {group} and {owner[entry.symbol]}")
                if entry.symbol.startswith(CRYPTO_SYMBOL_PREFIXES):
                    raise ValueError(f"{entry.symbol} would be routed to the crypto session provider")
                owner[entry.symbol] = group
        if len(owner) > self.max_symbols:
            raise ValueError(f"Universe has {len(owner)} symbols; max_symbols is {self.max_symbols}")
        return self

    @property
    def symbols(self) -> tuple[str, ...]:
        return tuple(sorted(entry.symbol for entries in self.groups.values() for entry in entries))

    def contract_documents(self) -> dict[str, dict[str, Any]]:
        return {
            entry.symbol: {"ticker": entry.symbol, "name": entry.symbol, "asset_class": "equity"}
            for entries in self.groups.values()
            for entry in entries
        }

    def asset_classes(self) -> dict[str, str]:
        """Symbol -> asset class for the outcome report: ``etf_equity``, ``rates_credit``, ``metals``
        (an ``etf*`` group split by sector) or ``single_stock`` (every other group)."""
        by_sector = {"etf_rates_credit": "rates_credit", "etf_metals": "metals"}
        return {
            entry.symbol: by_sector.get(entry.sector, "etf_equity") if group.startswith("etf") else "single_stock"
            for group, entries in self.groups.items()
            for entry in entries
        }

    def outcome_asset_classes(self) -> dict[str, str]:
        """``asset_classes`` for the outcome report, with the research ETF cohorts beneath it so a
        symbol removed from the configured universe (BIL, SHY) keeps its class in journaled rows.
        The configured universe is authoritative where both list a symbol."""
        research = {
            symbol: cohort if cohort in ("rates_credit", "metals") else "etf_equity"
            for cohort, symbols in ETF_RESEARCH_UNIVERSE.cohorts
            for symbol in symbols
        }
        return {**research, **self.asset_classes()}

    def sector_groups(self) -> dict[str, list[str]]:
        groups: dict[str, list[str]] = {}
        for entries in self.groups.values():
            for entry in entries:
                if entry.sector != "unknown":
                    groups.setdefault(f"sector_{entry.sector}", []).append(entry.symbol)
        return {name: sorted(members) for name, members in sorted(groups.items())}


class AprioriConfig(BaseModel):
    """Catalog paper probes (see docs/apriori-alphas.md). Enabled means eligible to run;
    nothing trades unless an operator enrolled the catalog version and it is live."""

    enabled: bool = True
    pead_entry_path: str = "config/research/apriori/pead-v2.json"
    max_drift_cards_per_session: int = Field(default=1, ge=0)
    # Open PEAD positions (20-session holds) at or above which the 10:35 scan sends no
    # drift card, so the probe can never crowd native cards out of max_concurrent_positions.
    max_open_drift_positions: int = Field(default=4, ge=0)
    # The frozen study entered at 10:35 prices: a decision scan that reaches its drift
    # decision more than this long after its slot journals the decision skipped instead.
    max_drift_lateness_seconds: int = Field(default=900, gt=0)
    # The PEAD card's measured base rate (docs/pead-base-rate-2026-10-30.md): an immutable file pinned by SHA-256.
    pead_base_rate_path: Path = Field(default=Path("config/research/pead-base-rate-v1.json"), validate_default=True)
    pead_base_rate_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")

    @field_validator("pead_base_rate_path", mode="after")
    @classmethod
    def _resolve_pead_base_rate_path(cls, value: Path) -> Path:
        """A relative path must mean the same file for the daemon, an operator CLI invocation and a test alike."""
        if value.is_absolute():
            return value
        return (WORKSPACE_ROOT / value).resolve()


class ScanBudget(StrEnum):
    FULL = "full"  # scheduled scans: per-scan, per-session and per-group limits
    SESSION = "session"  # operator scans: per-session and per-group limits only
    NONE = "none"  # explicit --no-budget or dry runs
    JOURNAL_ONLY = "journal_only"  # the daemon's swing and intraday jobs: collect, rank and journal, send nothing


# Unlevered, long-only ETFs on a headline US equity benchmark (a total-market, large-, mid- or small-cap segment
# index in cap or equal weight, the Dow 30, the Nasdaq-100). Sector, style, factor, dividend, thematic,
# international, bond and commodity ETFs stay eligible. SPYM replaced SPLG: the 2026-10-15 Alpaca asset
# snapshot lists no SPLG.
DEFAULT_BROAD_INDEX_ETFS: tuple[str, ...] = (
    *("SPY", "VOO", "IVV", "SPYM", "RSP"),  # S&P 500, cap and equal weight
    *("VTI", "ITOT", "SCHB", "IWV"),  # total market
    *("IWB", "VV", "SCHX", "OEF"),  # large cap, S&P 100
    *("QQQ", "QQQM", "DIA"),  # Nasdaq-100, Dow 30
    *("MDY", "IJH", "IWR", "VO"),  # mid cap
    *("IWM", "IJR", "VB"),  # small cap
)


class ScanConfig(BaseModel):
    max_cards_per_scan: int = Field(default=1, ge=0)
    max_cards_per_session: int = Field(default=2, ge=0)
    max_cards_per_group_per_session: int = Field(default=1, ge=1)
    max_llm_evaluations_per_scan: int = Field(default=4, ge=1)
    min_bar_coverage: float = Field(default=0.8, ge=0, le=1)
    coverage_sessions: int = Field(default=10, ge=1)
    coverage_reference_symbol: str = Field(default="SPY", pattern=r"^[A-Z][A-Z.]{0,5}$")
    # Frozen setup-study ranker (ranker.json) scored in shadow at RANK. Evidence only:
    # it never changes ranking, the card budget or any card. None records features only.
    shadow_ranker_artifact: Path | None = None
    # An unrestricted scan never sends a native card on these names (a card-selection rule in run_scan, not an
    # entry-risk rule): they are still collected, ranked and journaled. A restricted scan still cards them.
    # An empty tuple turns the rule off.
    broad_index_etfs: tuple[str, ...] = DEFAULT_BROAD_INDEX_ETFS

    @field_validator("broad_index_etfs", mode="after")
    @classmethod
    def _broad_index_symbols(cls, symbols: tuple[str, ...]) -> tuple[str, ...]:
        if len(set(symbols)) != len(symbols) or any(not re.fullmatch(r"[A-Z][A-Z.]{0,5}", s) for s in symbols):
            raise ValueError("scan.broad_index_etfs must be distinct upper-case symbols")
        return symbols

    @field_validator("shadow_ranker_artifact", mode="after")
    @classmethod
    def _resolve_shadow_ranker_artifact(cls, value: Path | None) -> Path | None:
        """A relative path must mean the same file for the daemon, an operator CLI
        invocation and a test alike, regardless of each one's own working directory."""
        if value is None or value.is_absolute():
            return value
        return (WORKSPACE_ROOT / value).resolve()


# A New York wall-clock time, "HH:MM" on the 24-hour clock.
HHMM_PATTERN = r"^(?:[01]\d|2[0-3]):[0-5]\d$"


CardValidity = Literal["session_close", "next_session_close"]
CardPolicyMode = Literal["off", "preview", "enforce"]


class CardPolicyConfig(BaseModel):
    """Measured-evidence card policy, statistics worker and card validity (docs/card-evidence.md).

    The code default is off; the shipped config runs ``enforce`` at 0.0 (operator decision 2026-10-30,
    after ``preview`` from 2026-10-28, which journals ``would_withhold`` and still sends). The evidence block is always rendered. It
    withholds native cards only on complete, time-matured evidence whose posterior expected excess R
    (``net_excess_r_v1``: a frozen replay prior shrunk toward the live record) is below
    ``min_measured_ev`` (partial, stale or missing evidence never withholds; alpha, probe and drift
    cards are exempt) and is not a risk rule.
    """

    model_config = {"extra": "forbid"}

    mode: CardPolicyMode = "off"
    min_measured_ev: float | None = Field(default=None, allow_inf_nan=False)
    min_mature_cards: int = Field(default=20, ge=1)
    stats_window_days: int = Field(default=90, ge=1, le=365)
    stats_time_et: str = "08:30"
    stats_poll_seconds: int = Field(default=300, ge=10, le=3600)
    stats_max_age_seconds: int = Field(default=345600, gt=0)
    validity: CardValidity = "session_close"
    # The frozen replay prior (docs/card-stats-prior-2026-10-28.md): an immutable file pinned by SHA-256.
    prior_path: Path = Field(default=Path("config/research/card-stats-prior-v2.json"), validate_default=True)
    prior_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")

    @field_validator("prior_path", mode="after")
    @classmethod
    def _resolve_prior_path(cls, value: Path) -> Path:
        """A relative path must mean the same file for the daemon, an operator CLI invocation and a test alike."""
        if value.is_absolute():
            return value
        return (WORKSPACE_ROOT / value).resolve()

    @field_validator("mode", mode="before")
    @classmethod
    def yaml_off(cls, value: Any) -> Any:
        # YAML 1.1 reads a bare `off` as False; that spelling means "off". `on`/True stays invalid.
        return "off" if value is False else value

    @field_validator("stats_time_et")
    @classmethod
    def valid_time(cls, value: str) -> str:
        if not re.fullmatch(HHMM_PATTERN, value):
            raise ValueError(f"Invalid HH:MM time: {value}")
        return value

    @model_validator(mode="after")
    def threshold_when_active(self):
        if self.mode != "off" and self.min_measured_ev is None:
            raise ValueError("card_policy.min_measured_ev is required when mode is preview or enforce")
        if self.stats_max_age_seconds <= self.stats_poll_seconds:
            raise ValueError("card_policy.stats_max_age_seconds must exceed stats_poll_seconds")
        return self


BookSizingMode = Literal["off", "preview", "enforce"]


class BookSizingConfig(BaseModel):
    """Book-aware sizing: a card's size against the book's daily dollar-vol budget (docs/card-evidence.md).

    ``preview`` (default) journals the factor and shows it on the card without changing size;
    ``enforce`` scales every tier by it. The factor never raises size; missing covariance never
    blocks. Equities only; the shadow optimiser cross-check never reaches size or orders.
    """

    model_config = {"extra": "forbid"}

    mode: BookSizingMode = "preview"
    max_portfolio_daily_vol_pct: float = Field(default=0.008, gt=0.0, le=0.1, allow_inf_nan=False)
    lookback_sessions: int = Field(default=120, ge=20, le=750)
    min_observations: int = Field(default=60, ge=20, le=750)
    shadow_optimizer: bool = True

    @field_validator("mode", mode="before")
    @classmethod
    def yaml_off(cls, value: Any) -> Any:
        # YAML 1.1 reads a bare `off` as False; that spelling means "off".
        return "off" if value is False else value

    @model_validator(mode="after")
    def window_covers_floor(self) -> BookSizingConfig:
        if self.lookback_sessions < self.min_observations:
            raise ValueError("book_sizing.lookback_sessions must be at least min_observations")
        return self


EntryBlockMode = Literal["off", "preview", "enforce"]


class CorporateActionsConfig(BaseModel):
    """Corporate-action ingestion and its consumers (docs/corporate-actions.md).

    The daemon captures the desk's symbols once per New York date over a rolling
    ``process_date`` window. ``entry_block`` ships ``preview``: a structural action (anything but a
    cash dividend) effective within ``post_days`` behind or ``pre_days`` ahead is journaled on the
    card and shown as a line; ``enforce`` refuses the card. Stale or missing evidence never refuses.
    """

    model_config = {"extra": "forbid"}

    enabled: bool = True
    entry_block: EntryBlockMode = "preview"
    pre_days: int = Field(default=7, ge=0, le=60)
    post_days: int = Field(default=5, ge=0, le=60)
    notes_horizon_days: int = Field(default=10, ge=0, le=90)
    lookback_days: int = Field(default=45, ge=1, le=365)
    lookahead_days: int = Field(default=120, ge=1, le=365)
    max_symbols: int = Field(default=600, ge=1, le=2000)
    chunk_size: int = Field(default=100, ge=1, le=500)
    max_actions: int = Field(default=5000, ge=1)
    poll_seconds: int = Field(default=300, ge=10, le=3600)
    max_age_seconds: int = Field(default=345600, gt=0)
    max_requests_per_minute: int = Field(default=60, ge=1, le=200)
    extra_symbols: list[str] = Field(default_factory=list, max_length=200)

    @field_validator("entry_block", mode="before")
    @classmethod
    def yaml_off(cls, value: Any) -> Any:
        # YAML 1.1 reads a bare `off` as False; that spelling means "off". `on`/True stays invalid.
        return "off" if value is False else value

    @field_validator("extra_symbols")
    @classmethod
    def equity_symbols(cls, symbols: list[str]) -> list[str]:
        if len(set(symbols)) != len(symbols) or any(not re.fullmatch(r"[A-Z][A-Z0-9.]{0,9}", s) for s in symbols):
            raise ValueError("corporate_actions.extra_symbols must be distinct upper-case equity symbols")
        return symbols

    @model_validator(mode="after")
    def age_exceeds_poll(self) -> CorporateActionsConfig:
        if self.max_age_seconds <= self.poll_seconds:
            raise ValueError("corporate_actions.max_age_seconds must exceed poll_seconds")
        return self


class NewsConfig(BaseModel):
    """News as measured context (docs/news-context.md).

    One bounded news fetch for the ranked native equity candidates' symbols on every scan that ranks
    candidates without a timeframe (the scheduled universe scans, operator ``/scan`` and
    ``scan --dry-run``); the intraday job never fetches. The first ``max_scored_per_scan`` ranked
    symbols with items are scored by the LLM (tone, catalyst), the rest keep counts and headlines;
    ``--no-llm`` scans score nothing. The block is context on the card and in the journal, attributed
    by ``cards outcomes``; nothing reads it as a gate or signal.
    """

    model_config = {"extra": "forbid"}

    enabled: bool = True
    window_hours: int = Field(default=48, ge=1, le=168)
    max_items_per_symbol: int = Field(default=12, ge=1, le=100)
    max_symbols_per_item: int = Field(default=5, ge=1, le=50)
    max_scored_per_scan: int = Field(default=6, ge=1, le=50)
    max_headlines_recorded: int = Field(default=5, ge=1, le=20)
    chunk_size: int = Field(default=50, ge=1, le=200)
    max_items_per_fetch: int = Field(default=1000, ge=50, le=5000)
    max_requests_per_minute: int = Field(default=100, ge=1, le=200)
    fetch_timeout_seconds: float = Field(default=15.0, gt=0, le=120, allow_inf_nan=False)
    score_timeout_seconds: float = Field(default=20.0, gt=0, le=120, allow_inf_nan=False)
    model: str | None = None


class LLMGateConfig(BaseModel):
    """The native-card LLM gate (docs/superpowers/specs/2026-10-27-llm-gate-hygiene-design.md).

    Each gate call has one deadline, ``timeout_seconds``, enforced by the evaluator and passed to the
    client. A timeout, a provider error or an invalid reply never approves a native card.
    """

    model_config = {"extra": "forbid"}

    timeout_seconds: float = Field(default=60.0, gt=0, le=180, allow_inf_nan=False)


class EarningsCaptureConfig(BaseModel):
    """Dated earnings-calendar capture (docs/superpowers/specs/2026-11-06-earnings-capture-design.md).

    The daemon captures the Nasdaq forward earnings calendar once per New York weekday for the next
    ``horizon_days`` calendar days and journals it. Research and context, and the release exit's second source
    beside the live Nasdaq lookup (off, it leaves the live lookup only, so ``unknown`` is more likely). It is also the
    earnings blackout's fallback when the live lookup fails; with it off under ``risk.earnings_calendar_unknown:
    closed``, a single failed live page refuses equity entries.
    """

    model_config = {"extra": "forbid"}

    enabled: bool = False
    horizon_days: int = Field(default=28, ge=7, le=42)


class FilingVetoConfig(BaseModel):
    """The filing veto (docs/superpowers/specs/2026-11-06-release-exit-filing-veto-design.md, section 4).

    With ``capture`` the daemon journals each covered symbol's recent negative EDGAR filings (late-filing
    notices, adverse 8-K items, offering prospectuses) after 06:00 New York and ``pre_scan_minutes`` before
    each suggestion scan. ``entry_block`` ``preview`` labels a long equity card whose issuer filed one within
    its category's window (calendar days); ``enforce`` refuses it for the ``enforce_categories`` only (the code
    default is all three; the shipped config enforces ``late_filing`` and ``adverse_8k`` since 2026-11-16 and
    leaves ``offering`` journal-only). Catalog, paper-probe and alpha cards are exempt. Stale, missing or
    uncovered evidence never refuses, and a short never evaluates the rule.
    """

    model_config = {"extra": "forbid"}

    capture: bool = False
    entry_block: EntryBlockMode = "off"
    late_filing_days: int = Field(default=30, ge=1, le=120)
    adverse_8k_days: int = Field(default=60, ge=1, le=120)
    offering_days: int = Field(default=7, ge=1, le=120)
    pre_scan_minutes: int = Field(default=30, ge=10, le=120)
    max_age_seconds: int = Field(default=345600, gt=0)
    # Under ``enforce`` only these categories refuse; the others are journaled and labelled. All three by default.
    enforce_categories: tuple[FilingCategory, ...] = (
        FilingCategory.LATE_FILING,
        FilingCategory.ADVERSE_8K,
        FilingCategory.OFFERING,
    )

    @field_validator("entry_block", mode="before")
    @classmethod
    def yaml_off(cls, value: Any) -> Any:
        # YAML 1.1 reads a bare `off` as False; that spelling means "off". `on`/True stays invalid.
        return "off" if value is False else value

    @field_validator("enforce_categories")
    @classmethod
    def _categories_valid(cls, value: tuple[FilingCategory, ...]) -> tuple[FilingCategory, ...]:
        if not value:
            raise ValueError("enforce_categories must not be empty")
        if len(set(value)) != len(value):
            raise ValueError("enforce_categories must be distinct")
        return value

    def enforced_windows(self) -> dict[str, int]:
        """``windows()`` restricted to ``enforce_categories``: the windows whose filings refuse under ``enforce``."""
        return {category: days for category, days in self.windows().items() if category in self.enforce_categories}

    def windows(self) -> dict[str, int]:
        """Each veto category's window before the decision date, in calendar days (``filing_date`` inclusive).

        Keyed by the ``FilingCategory`` members, typed ``str`` so it is the ``Mapping[str, int]`` the
        ``filing_veto`` rule reads (``Mapping`` is invariant in its key type).
        """
        return {
            FilingCategory.LATE_FILING: self.late_filing_days,
            FilingCategory.ADVERSE_8K: self.adverse_8k_days,
            FilingCategory.OFFERING: self.offering_days,
        }


class ReleaseExitConfig(BaseModel):
    """The release exit (docs/superpowers/specs/2026-11-06-release-exit-filing-veto-design.md, section 3).

    Once per New York trading day, at the first five-minute tick from ``minutes_before_close`` before the
    calendar's close (an early close honoured), one pass finds every tracked native equity position whose next
    earnings report falls before the next session's open. ``preview`` journals the pass and sends one notice per
    such position; ``enforce`` (shipped since 2026-11-16; the code default is ``off``) closes it through
    ``PositionCloseService``. An ``unknown`` status never closes.
    """

    model_config = {"extra": "forbid"}

    mode: EntryBlockMode = "off"
    minutes_before_close: int = Field(default=30, ge=10, le=120)

    @field_validator("mode", mode="before")
    @classmethod
    def yaml_off(cls, value: Any) -> Any:
        # YAML 1.1 reads a bare `off` as False; that spelling means "off". `on`/True stays invalid.
        return "off" if value is False else value


class ScorecardConfig(BaseModel):
    """The weekly lane scorecard (docs/superpowers/specs/2026-11-14-catalog-auto-entry-scorecard-design.md, part C).

    The daemon's 15-minute job sends one Telegram message per ISO week, the first tick at or after the latest
    ``due_weekday`` (Monday 0 .. Sunday 6) ``due_time_et`` New York time, so a daemon that was down at the due time
    publishes the missed week on its next tick. ``activity_days`` New York days of activity, ``record_days`` trailing
    days of realized and counterfactual record. The code default is on; it registers only in the daemon.
    """

    model_config = {"extra": "forbid"}

    enabled: bool = True
    due_weekday: int = Field(default=5, ge=0, le=6)
    due_time_et: str = "09:00"
    activity_days: int = Field(default=7, ge=1, le=90)
    record_days: int = Field(default=90, ge=7, le=180)

    @field_validator("due_time_et")
    @classmethod
    def valid_time(cls, value: str) -> str:
        if not re.fullmatch(HHMM_PATTERN, value):
            raise ValueError(f"Invalid HH:MM time: {value}")
        return value

    @model_validator(mode="after")
    def record_covers_activity(self):
        if self.record_days < self.activity_days:
            raise ValueError("scorecard.record_days must be at least activity_days")
        return self


class InsiderWatchConfig(BaseModel):
    """Insider watch cards (docs/superpowers/specs/2026-10-23-insider-watch-cards-design.md).

    The daemon captures each SEC filing date's Form 4 filings for cohort v3 once per New York date
    (from ``backfill_from`` on a first run); the 10:35 suggestion scan applies the frozen ``insider`` v1
    cluster rule to the merged history (``archive_dir`` quarterly data sets, then the journaled captures)
    and sends at most ``max_cards_per_session`` unvalidated watch cards (tap-only unless
    ``execution.auto_entry_catalog`` lists ``insider_watch``), none while
    ``max_open_positions`` watch positions are open, each capped at ``max_risk_per_trade_usd``.
    """

    model_config = {"extra": "forbid"}

    enabled: bool = False
    max_cards_per_session: int = Field(default=2, ge=1, le=10)
    max_open_positions: int = Field(default=4, ge=1, le=20)
    max_risk_per_trade_usd: float = Field(default=100.0, gt=0, le=10000, allow_inf_nan=False)
    archive_dir: Path = Field(default=Path("~/agentic-trader-research/insider-filings-cache"), validate_default=True)
    backfill_from: date = date(2026, 10, 1)
    # The pooled lane's bar cache holding the cube the insider v1 study ran on: its raw daily bars give the
    # plausibility filter of every archived trade exactly as the study applied it (read once per process).
    pooled_cache_dir: Path = Field(default=Path("~/agentic-trader-research/pooled-cache-v1"), validate_default=True)

    @field_validator("archive_dir", "pooled_cache_dir")
    @classmethod
    def expand_home(cls, value: Path) -> Path:
        return value.expanduser()


DEFAULT_CORRELATION_GROUPS: dict[str, list[str]] = {
    "us_broad_market": ["/MES", "/ES", "SPY", "VOO", "IVV"],
    "us_tech": ["/MNQ", "/NQ", "QQQ", "XLK"],
    "us_smallcap": ["/M2K", "/RTY", "IWM"],
    "gold": ["/MGC", "/GC", "GLD", "IAU"],
    "crude_oil": ["/MCL", "/CL", "USO"],
    "us_treasuries": ["/ZN", "/ZB", "TLT", "IEF"],
    "crypto_btc": ["BTC/USD", "BTCUSD", "/MBT", "BITO"],
    "crypto_eth": ["ETH/USD", "ETHUSD", "/MET"],
}


class PortfolioConfig(BaseModel):
    cash: float = Field(default=100000.0, gt=0, allow_inf_nan=False)
    max_stop_risk_pct: float = Field(default=0.02, gt=0, le=1, allow_inf_nan=False)
    max_notional_exposure: float = 60000.0
    max_concurrent_contracts: int = 2
    max_concurrent_positions: int = 4
    # Open plus in-flight catalog, watch, probe and alpha positions at which a non-native entry is refused at
    # admission and the catalog sources stop carding, so natives keep the rest of ``max_concurrent_positions``.
    # None (the code default) applies no non-native ceiling. A capacity rule, not an entry-risk rule.
    max_non_native_positions: int | None = Field(default=None, ge=1)
    default_equity_risk_dollars: float = 250.0
    max_futures_exposure: float = 40000.0
    max_equity_exposure: float = 40000.0
    max_crypto_exposure: float = 20000.0
    max_correlated_positions: int = 1
    max_correlation_threshold: float = 0.85
    enable_dynamic_correlation: bool = False
    correlation_groups: dict[str, list[str]] = Field(default_factory=lambda: dict(DEFAULT_CORRELATION_GROUPS))

    @model_validator(mode="after")
    def _non_native_cap_fits_the_book(self) -> PortfolioConfig:
        cap = self.max_non_native_positions
        if cap is not None and cap > self.max_concurrent_positions:
            raise ValueError(
                f"max_non_native_positions ({cap}) cannot exceed max_concurrent_positions "
                f"({self.max_concurrent_positions})"
            )
        return self


class RiskConfig(BaseModel):
    min_risk_reward_ratio: float = 2.0
    min_stop_atr_multiple: float = 1.5
    deduplication_hours: int = 12
    lockout_pre_event_minutes: int = 60
    lockout_post_event_minutes: int = 30
    earnings_blackout_days: int = Field(default=7, ge=0)
    # The static tier-1 calendar (docs/production.md, "Tier-1 calendar renewal"): an immutable file, pinned by
    # SHA-256 when set. An expired or invalid calendar leaves the lockout unverified; `open` only labels that,
    # `closed` refuses new entries.
    macro_calendar_path: Path = Field(default=Path("config/calendar/us-tier1-v1.json"), validate_default=True)
    macro_calendar_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    macro_calendar_unknown: Literal["open", "closed"] = "open"
    macro_calendar_renewal_days: int = Field(default=30, ge=1)
    # When neither the live Nasdaq lookup nor the journaled dated capture can vouch for an equity's earnings
    # calendar: `open` labels the card unverified, `closed` refuses the entry.
    earnings_calendar_unknown: Literal["open", "closed"] = "open"

    @field_validator("macro_calendar_path", mode="after")
    @classmethod
    def _resolve_macro_calendar_path(cls, value: Path) -> Path:
        """A relative path must mean the same file for the daemon, an operator CLI invocation and a test alike."""
        if value.is_absolute():
            return value
        return (WORKSPACE_ROOT / value).resolve()


class TrendPullbackConfig(BaseModel):
    enabled: bool = True
    # False stops the strategy emitting short setups (longs unaffected); see
    # docs/setup-baserates-short-2026-09-23.md.
    allow_short: bool = True
    daily_ema_fast: int = 50
    daily_ema_slow: int = 200
    trigger_ema_span: int = 20
    trigger_atr_distance_mult: float = 0.5
    rsi_period: int = 14
    rsi_oversold: float = 40.0
    rsi_oversold_dip: float = 45.0
    rsi_overbought: float = 60.0
    rsi_overbought_surge: float = 55.0
    atr_period: int = 14
    atr_multiplier: float = 1.5


class SqueezeBreakoutConfig(BaseModel):
    enabled: bool = True
    # False stops the strategy emitting short setups (longs unaffected); see
    # docs/setup-baserates-short-2026-09-23.md.
    allow_short: bool = True
    bb_length: int = 20
    bb_std: float = 2.0
    kc_length: int = 20
    kc_atr_mult: float = 1.5
    min_squeeze_bars: int = 5
    volume_factor: float = 1.3
    volume_sma_period: int = 20


class StrategyConfig(BaseModel):
    mode: str = DEFAULT_STRATEGY_MODE  # "single", "parallel"
    active_strategy: str = DEFAULT_ACTIVE_STRATEGY  # Used when mode == "single"
    active_strategies: list[str] = Field(
        default_factory=lambda: list(DEFAULT_ACTIVE_STRATEGIES)
    )  # Used when mode == "parallel"
    conflict_resolution: str = DEFAULT_CONFLICT_RESOLUTION  # "netting", "highest_conviction", "first"
    strategy_allocations: dict[str, float] = Field(default_factory=lambda: dict(DEFAULT_STRATEGY_ALLOCATIONS))
    trend_pullback: TrendPullbackConfig = Field(default_factory=TrendPullbackConfig)
    squeeze_breakout: SqueezeBreakoutConfig = Field(default_factory=SqueezeBreakoutConfig)


class SchedulerConfig(BaseModel):
    misfire_grace_seconds: int = Field(default=60, gt=0)
    # The suggestion-scan cron jobs only: a sleeping host's late wake still runs the scan;
    # the session check, card freshness and apriori.max_drift_lateness_seconds bound it.
    suggestion_scan_misfire_grace_seconds: int = Field(default=1800, gt=0)
    cron_hour_interval: int = 4
    macro_briefing_enabled: bool = True
    macro_briefing_hour: int = 12
    macro_briefing_minute: int = 30
    intraday_scan_enabled: bool = True
    intraday_interval_minutes: int = 15
    suggestion_scan_times_et: list[str] = Field(default_factory=lambda: ["10:35", "14:35"])

    @field_validator("suggestion_scan_times_et")
    @classmethod
    def valid_times(cls, value: list[str]) -> list[str]:
        # An empty list is the documented operator off switch: no cron suggestion scans.
        if len(set(value)) != len(value):
            raise ValueError("suggestion_scan_times_et requires distinct HH:MM times")
        for item in value:
            if not re.fullmatch(HHMM_PATTERN, item):
                raise ValueError(f"Invalid HH:MM time: {item}")
        return value


class RegimeConfig(BaseModel):
    vix_compressed_threshold: float = DEFAULT_VIX_COMPRESSED_THRESHOLD
    vix_elevated_threshold: float = DEFAULT_VIX_ELEVATED_THRESHOLD
    vix_extreme_threshold: float = DEFAULT_VIX_EXTREME_THRESHOLD
    vix_watch_threshold: float = 18.0
    elevated_min_rr: float = Field(default=2.2, ge=2)
    extreme_min_rr: float = Field(default=2.5, ge=2)
    cache_ttl_seconds: int = 900
    yield_curve_enabled: bool = True
    hy_oas_elevated_threshold: float = 3.50  # 350 bps
    hy_oas_critical_threshold: float = 5.00  # 500 bps
    # The UNKNOWN macro stress policy, applied when a decision input (3m, 2y, 10y, HY OAS) is missing.
    # Below 1.0 by validation: a missing feed never sizes at full risk.
    unknown_risk_multiplier: float = Field(default=0.5, ge=0.10, lt=1.0)
    unknown_breakout_allowed: bool = False


class FrictionConfig(BaseModel):
    enabled: bool = True
    futures_commission_per_contract: float = 0.62
    equity_commission_per_share: float = 0.005
    futures_slippage_points: float = 0.25
    equity_slippage_pct: float = 0.0002


class RedundancyConfig(BaseModel):
    enabled: bool = False
    fallback_mode: str = ExecutionMode.PAPER
    max_consecutive_failures: int = 3
    recovery_probe_interval_seconds: float = 60.0
    auto_failback: bool = True


class PositionSizingConfig(BaseModel):
    mode: SizingMode = SizingMode.STATIC
    target_risk_pct: float = 0.005  # 0.5% of cash
    target_futures_risk_dollars: float = 300.0
    default_equity_risk_dollars: float = 250.0
    max_contracts_per_trade: int = 4
    min_contracts: int = 1
    max_shares_per_trade: int = 500
    min_shares: float = 1.0
    max_risk_pct_cap: float = 0.01  # Hard ceiling: no single trade or tier can exceed 1.0% capital risk
    max_trade_notional_cap: float = 30000.0  # Max notional for a single trade (50% of $60k portfolio cap)
    drawdown_gating_enabled: bool = True  # Dynamically haircut sizes during portfolio drawdown
    drawdown_haircut_threshold_pct: float = Field(default=0.03, ge=0, lt=1, allow_inf_nan=False)
    max_drawdown_stop_pct: float = Field(default=0.06, gt=0, le=1, allow_inf_nan=False)
    drawdown_min_risk_multiplier: float = Field(default=0.10, gt=0, le=1, allow_inf_nan=False)
    suggest_tiers_enabled: bool = True  # Suggest Half, Base, and Max sizing tiers in Telegram

    @model_validator(mode="after")
    def validate_drawdown_thresholds(self):
        if self.drawdown_haircut_threshold_pct >= self.max_drawdown_stop_pct:
            raise ValueError("Drawdown haircut threshold must be below the sizing halt")
        return self


# The computed readiness check for the operator's trading halt; the quiet-hours summary lists it first.
TRADING_HALT_CHECK = "trading_halt"
# Readiness checks for unresolved broker work: quiet hours can never mute them.
BROKER_WORK_CHECKS = ("entry_recovery", "entry_cancellation", "close_recovery")

# Every readiness check name an incident can carry. Spelled out because config must not import diagnostics;
# a test pins it against HealthComponent and the computed readiness checks.
READINESS_CHECK_NAMES = frozenset(
    {
        "reconciliation",
        "worker",
        "scan",
        "telegram",
        "delivery",
        "accounting",
        "alpha_observer",
        "alpha_decisions",
        "alpha_daily_panel",
        "card_stats",
        "corporate_actions",
        "insider_capture",
        "earnings_capture",
        "filings_capture",
        "daemon_started",
        "alpha_registry",
        "entry_recovery",
        "entry_cancellation",
        "outbox",
        "close_recovery",
        TRADING_HALT_CHECK,
        "broker_stream",
        "macro_calendar",
        "event_loop",
        "storage",
        "endpoint",
    }
)


QUIET_HOURS_TIME_HINT = 'quote the time, e.g. "09:15"'


class QuietHoursConfig(BaseModel):
    enabled: bool = False
    alert_start_et: time = time(9, 15)
    alert_end_et: time = time(16, 30)
    # endpoint and storage are exempt by default: while either fails, the broker-work checks go unobserved.
    exempt_components: list[str] = Field(default_factory=lambda: [*BROKER_WORK_CHECKS, "endpoint", "storage"])

    @field_validator("alert_start_et", "alert_end_et", mode="before")
    @classmethod
    def require_quoted_time(cls, value: Any) -> Any:
        # YAML 1.1 reads an unquoted 10:00 as the integer 600, which pydantic would turn into 00:10 UTC.
        # ValueError, not TypeError: pydantic reports only ValueError as a ValidationError.
        if not isinstance(value, str | time):
            raise ValueError(  # noqa: TRY004
                f"Quiet hours times must be New York wall-clock strings, not {type(value).__name__}; "
                f"{QUIET_HOURS_TIME_HINT}"
            )
        return value

    @field_validator("alert_start_et", "alert_end_et")
    @classmethod
    def require_wall_clock_time(cls, value: time) -> time:
        if value.tzinfo is not None:
            raise ValueError(
                f"Quiet hours times are New York wall-clock and take no UTC offset; {QUIET_HOURS_TIME_HINT}"
            )
        return value

    @model_validator(mode="after")
    def validate_window(self):
        if self.alert_start_et >= self.alert_end_et:
            raise ValueError("Quiet hours alert_start_et must be before alert_end_et")
        unknown = [name for name in self.exempt_components if name not in READINESS_CHECK_NAMES]
        if unknown:
            raise ValueError(f"Unknown quiet-hours exempt components: {', '.join(unknown)}")
        missing = [name for name in BROKER_WORK_CHECKS if name not in self.exempt_components]
        if missing:
            raise ValueError(
                "Quiet hours exempt_components must list every broker-work check; "
                f"broker-work checks always page: missing {', '.join(missing)}"
            )
        return self


class OperationsConfig(BaseModel):
    notifications_enabled: bool = True
    startup_grace_seconds: float = Field(default=120, ge=0, allow_inf_nan=False)
    failure_seconds: float = Field(default=120, gt=0, allow_inf_nan=False)
    recovery_seconds: float = Field(default=60, gt=0, allow_inf_nan=False)
    reminder_seconds: float = Field(default=3600, gt=0, allow_inf_nan=False)
    probe_timeout_seconds: float = Field(default=5, gt=0, le=30, allow_inf_nan=False)
    snapshot_max_age_seconds: float = Field(default=30, gt=0, allow_inf_nan=False)
    healthy_observation_days: int = Field(default=30, ge=1)
    retention_interval_seconds: float = Field(default=3600, gt=0, allow_inf_nan=False)
    retention_batch_size: int = Field(default=1000, ge=1, le=10000)
    quiet_hours: QuietHoursConfig = Field(default_factory=QuietHoursConfig)


class AccountingConfig(BaseModel):
    refresh_seconds: float = Field(default=60, gt=0, le=3600, allow_inf_nan=False)
    max_age_seconds: float = Field(default=180, gt=0, allow_inf_nan=False)
    max_pages: int = Field(default=100, ge=1, le=1000)
    cash_tolerance: float = Field(default=0.01, ge=0, le=0.01, allow_inf_nan=False)
    # Reads per refresh when a fill tears the import (GETs only; see AccountLedgerService.refresh). Bounded so a
    # preflight queued behind another retrying refresh still sleeps at most 12 s of its 60 s entry lease.
    import_attempts: int = Field(default=3, ge=1, le=3)
    import_retry_delay_seconds: float = Field(default=2.0, ge=0, le=3, allow_inf_nan=False)

    @model_validator(mode="after")
    def validate_freshness(self):
        if self.max_age_seconds <= self.refresh_seconds:
            raise ValueError("Accounting freshness limit must exceed refresh interval")
        return self


class CardFreshnessConfig(BaseModel):
    enabled: bool = True
    fresh_seconds: float = Field(default=1800, gt=0)
    fresh_max_r: float = Field(default=0.25, gt=0)
    reprice_min_risk_fraction: float = Field(default=0.5, gt=0, lt=1)


class ExecutionConfig(BaseModel):
    journal_history_days: int = Field(default=7, ge=1, le=90)
    journal_max_pages: int = Field(default=20, ge=1, le=100)
    entry_preflight_lease_seconds: float = Field(default=60, gt=0, le=300)
    # An entry capture torn by broker state moving (a sibling fill) is read again, GETs only; the
    # worst case sleeps 2 x 3 s; the binding limit is the 30 s entry_evidence_max_age_seconds (the
    # lease, 60 s, is looser), which the first read starts and retries only age.
    entry_capture_attempts: int = Field(default=3, ge=1, le=3)
    entry_capture_retry_delay_seconds: float = Field(default=1.0, ge=0, le=3, allow_inf_nan=False)
    entry_queue_max_age_seconds: float = Field(default=120, gt=0)
    signal_max_age_seconds: float = Field(default=14400, gt=0)
    entry_quote_max_age_seconds: float = Field(default=120, gt=0, le=300, allow_inf_nan=False)
    entry_clock_max_age_seconds: float = Field(default=60, gt=0, le=300, allow_inf_nan=False)
    entry_trade_max_age_seconds: float = Field(default=300, gt=0, le=900, allow_inf_nan=False)
    entry_evidence_max_age_seconds: float = Field(default=30, gt=0, le=120, allow_inf_nan=False)
    entry_max_price_drift_pct: float = Field(default=0.01, gt=0, le=0.1)
    worker_interval_seconds: float = Field(default=2, gt=0, le=60)
    worker_batch_size: int = Field(default=20, ge=1, le=100)
    notification_delivery_timeout_seconds: float = Field(default=60, gt=0)
    notification_lease_seconds: float = Field(default=120, gt=0)
    notification_max_attempts: int = Field(default=8, ge=1, le=100)
    notification_retry_seconds: float = Field(default=5, gt=0)
    notification_max_retry_seconds: float = Field(default=900, gt=0)
    card_freshness: CardFreshnessConfig = Field(default_factory=CardFreshnessConfig)
    # "session": new native cards record a one-session entry lifetime (Alpaca only); "off": untimed GTC.
    native_entry_lifetime: Literal["off", "session"] = "off"
    # "paper": native suggestion-scan cards are entered automatically on the Alpaca paper account; "off": tap only.
    auto_entry: Literal["off", "paper"] = "off"
    # Catalog card sources the auto-entry sweep also enters (no LLM approval needed: their evidence is the frozen
    # rule): "pead" (the PEAD probe) and "insider_watch". Inert (a warning at load) unless `auto_entry` is "paper".
    auto_entry_catalog: tuple[Literal["pead", "insider_watch"], ...] = ()
    # Consecutive failed reconciliation passes of one timed signal's evidence read before it becomes a review halt
    # (1: first failure). A pass is the 60 s monitor plus one per stream update and scan.
    lifetime_evidence_review_after_failures: int = Field(default=5, ge=1, le=60)

    broker_request_timeout_seconds: float = Field(default=10, gt=0, le=60)
    stop_replace_timeout_seconds: float = Field(default=10, gt=0, le=60)
    close_cancel_timeout_seconds: float = Field(default=10, gt=0, le=60)
    close_cancel_poll_seconds: float = Field(default=0.25, gt=0, le=5)
    algorithm: str = "immediate"  # "immediate", "twap", "vwap"
    min_slice_quantity_futures: float = 2.0
    min_slice_quantity_equity: float = 100.0
    twap_slices: int = 4
    twap_interval_seconds: float = 5.0
    price_collar_ticks: float = 2.0
    price_collar_pct: float = 0.001
    vwap_intraday_profile: list[float] = Field(default_factory=lambda: [0.25, 0.15, 0.10, 0.10, 0.15, 0.25])

    @model_validator(mode="after")
    def validate_delivery_lease(self):
        if self.notification_delivery_timeout_seconds >= self.notification_lease_seconds:
            raise ValueError("Notification delivery timeout must be shorter than the claim lease")
        return self


class OptionsConfig(BaseModel):
    enabled: bool = True
    default_symbols: list[str] = Field(default_factory=lambda: ["SPY", "QQQ", "IWM"])
    max_expirations: int = Field(default=3, ge=1)
    risk_free_rate: float = DEFAULT_RISK_FREE_RATE
    cache_ttl_seconds: int = 60


class TelemetryConfig(BaseModel):
    health_observation_interval_seconds: float = Field(default=10, gt=0)
    notification_max_age_seconds: float = Field(default=1800, gt=0)
    reconciliation_max_age_seconds: float = Field(default=180, gt=0)
    telegram_max_age_seconds: float = Field(default=120, gt=0)
    worker_max_age_seconds: float = Field(default=30, gt=0)
    scan_max_age_seconds: float = Field(default=18000, gt=0)

    metrics_enabled: bool = True
    metrics_host: str = "0.0.0.0"
    metrics_port: int = 9108
    event_loop_sample_seconds: float = Field(default=1, gt=0)
    event_loop_warning_seconds: float = Field(default=2, gt=0)


class PairsConfig(BaseModel):
    p_value_threshold: float = 0.05
    min_half_life_bars: float = 1.0
    max_half_life_bars: float = 60.0
    lookback_days: int = 252
    z_score_lookback: int = 30
    z_entry_threshold: float = 2.0
    z_exit_threshold: float = 0.5
    default_pairs: list[tuple[str, str]] = Field(
        default_factory=lambda: [
            ("SPY", "QQQ"),
            ("SPY", "IWM"),
            ("QQQ", "IWM"),
            ("GLD", "SLV"),
            ("XLE", "USO"),
            ("V", "MA"),
            ("EWA", "EWC"),
        ]
    )


class BacktestConfig(BaseModel):
    initial_cash: float = DEFAULT_PORTFOLIO_CASH
    risk_free_rate: float = DEFAULT_RISK_FREE_RATE
    max_concurrent_positions: int = 4
    lookback: str = DEFAULT_BACKTEST_LOOKBACK
    monte_carlo_simulations: int = DEFAULT_MONTE_CARLO_SIMULATIONS
    monte_carlo_seed: int = DEFAULT_RANDOM_SEED
    min_warmup_bars: int = DEFAULT_MIN_WARMUP_BARS
    apply_friction: bool = True


class SessionConfig(BaseModel):
    enforce_rth: bool = True
    allow_extended_hours: bool = False
    timezone: str = "America/New_York"
    calendar_provider: str = DEFAULT_SESSION_CALENDAR_PROVIDER
    fallback_providers: list[str] = Field(default_factory=lambda: list(DEFAULT_SESSION_FALLBACK_PROVIDERS))
    cache_ttl_seconds: int = DEFAULT_SESSION_CACHE_TTL_SECONDS


class TrailingStopConfig(BaseModel):
    enabled: bool = True
    mode: str = DEFAULT_TRAILING_STOP_MODE  # "chandelier_atr" (quant ATR high-water mark), "breakeven_atr", "disabled"
    trail_trigger_r: float = DEFAULT_TRAIL_TRIGGER_R  # Profit in R-multiples before trailing stop activates
    trail_atr_multiple: float = DEFAULT_TRAIL_ATR_MULTIPLE  # Distance behind price/high-water mark in ATR multiples
    breakeven_trigger_r: float | None = None  # Explicit jump to break-even (opt-in; None = disabled in quant mode)
    breakeven_buffer_dollars: float = (
        DEFAULT_BREAKEVEN_BUFFER_DOLLARS  # Buffer beyond entry price when moving to break-even
    )
    trail_step_ticks: int = DEFAULT_TRAIL_STEP_TICKS  # Minimum ratchet step in ticks


class MarketDataEvidenceConfig(BaseModel):
    max_pages: int = Field(default=100, ge=1, le=1000)
    max_capture_bytes: int = Field(default=128 * 1024 * 1024, ge=1024)
    min_free_bytes: int = Field(default=1024 * 1024 * 1024, ge=0)


class MarketDataConfig(BaseModel):
    evidence: MarketDataEvidenceConfig = Field(default_factory=MarketDataEvidenceConfig)
    alpaca_feed: str = Field(default="sip", pattern="^(sip|iex)$")
    probe_symbol: str = Field(default="SPY", pattern="^[A-Z]{1,10}$")
    primary_equities_provider: str = DEFAULT_PRIMARY_EQUITIES_PROVIDER  # ExecutionMode.ALPACA, "yfinance"
    fallback_providers: list[str] = Field(default_factory=lambda: list(DEFAULT_FALLBACK_PROVIDERS))
    timeout_seconds: float = Field(default=DEFAULT_DATA_TIMEOUT_SECONDS, gt=0, le=120, allow_inf_nan=False)
    max_retries: int = DEFAULT_DATA_MAX_RETRIES
    retry_backoff_factor: float = DEFAULT_DATA_RETRY_BACKOFF_FACTOR
    scan_concurrency: int = Field(default=8, ge=1, le=32)
    # Alpaca data HTTP requests per minute for the scan fetcher; every page and retry counts.
    max_requests_per_minute: int = Field(default=150, ge=1, le=1000)
    # Deadline for one bar-read attempt (pacing, pages and alpaca-py's rate-limit waits included; a
    # non-deadline failure replays up to max_retries, each attempt with a fresh deadline);
    # `timeout_seconds` stays the per-request socket timeout and must fit inside it.
    bar_read_deadline_seconds: float = Field(default=30.0, gt=0, le=120, allow_inf_nan=False)
    # Scan bars: the scan fetcher and every reader in its units (the dynamic universe, the card labellers, the
    # doctor probe). "configured" reads `alpaca_feed`, which ALPACA_DATA_FEED overrides; "sip_delayed" reads SIP
    # with every request ending `sip_delay_minutes` back, since the free plan refuses a SIP end under 15 minutes
    # old. The floor is 16, not 15: an end exactly 15 minutes old sits on the entitlement edge, where request
    # queueing or clock skew turns it into a 403. Broker quotes (`AppConfig.alpaca_data_feed`) never follow this.
    scan_bars: Literal["configured", "sip_delayed"] = "configured"
    sip_delay_minutes: int = Field(default=16, ge=16, le=60)

    @model_validator(mode="after")
    def _deadline_covers_socket_timeout(self) -> MarketDataConfig:
        if self.bar_read_deadline_seconds < self.timeout_seconds:
            raise ValueError("market_data.bar_read_deadline_seconds must be at least timeout_seconds")
        return self

    @property
    def bars_feed(self) -> str:
        """The Alpaca feed scan bars are read on."""
        return "sip" if self.scan_bars == "sip_delayed" else self.alpaca_feed

    @property
    def bars_end_delay(self) -> timedelta | None:
        """How far before now every scan-bar request must end; ``None`` leaves request ends as given."""
        return timedelta(minutes=self.sip_delay_minutes) if self.scan_bars == "sip_delayed" else None


class DatabaseConfig(BaseModel):
    name: str = "signals"
    path: str | None = None
    url: str | None = None
    pool_size: int = DEFAULT_DB_POOL_SIZE
    max_overflow: int = DEFAULT_DB_MAX_OVERFLOW
    pool_timeout: float = DEFAULT_DB_POOL_TIMEOUT
    pool_recycle: int = DEFAULT_DB_POOL_RECYCLE
    echo: bool = DEFAULT_DB_ECHO
    max_retries: int = DEFAULT_DB_MAX_RETRIES
    retry_delay: float = DEFAULT_DB_RETRY_DELAY


class BrokerStreamConfig(BaseModel):
    reconnect_initial_seconds: float = Field(default=DEFAULT_STREAM_RECONNECT_INITIAL_SECONDS, gt=0)
    reconnect_max_seconds: float = Field(default=DEFAULT_STREAM_RECONNECT_MAX_SECONDS, gt=0)


class TelegramConfig(BaseModel):
    poll_timeout_seconds: int = Field(default=10, gt=0)
    read_timeout_seconds: float = Field(default=15, gt=0)
    connect_timeout_seconds: float = Field(default=10, gt=0)
    request_attempts: int = Field(default=3, ge=1, le=5)
    request_retry_delay_seconds: float = Field(default=1, gt=0)
    max_retry_after_seconds: float = Field(default=30, gt=0)
    poll_audit_interval_seconds: float = Field(default=60, gt=0)


class SessionWorkerConfig(BaseModel):
    """Bounded polling and explicit observation universe, separate from trading permissions."""

    enabled: bool = False
    feed: Literal["alpaca:sip", "alpaca:iex"] = "alpaca:sip"
    symbols: list[str] = Field(default_factory=lambda: ["SPY"], min_length=1, max_length=5)
    poll_seconds: int = Field(default=30, ge=10, le=60)
    poll_offset_seconds: int = Field(default=5, ge=0, lt=10)
    max_age_seconds: int = Field(default=180, ge=120, le=3600)

    @field_validator("symbols")
    @classmethod
    def stock_symbols(cls, symbols):
        if len(set(symbols)) != len(symbols) or any(not re.fullmatch(r"[A-Z][A-Z0-9.]{0,9}", s) for s in symbols):
            raise ValueError("Unique explicit US stock symbols required")
        return symbols


class SessionObservationConfig(SessionWorkerConfig):
    timeframe: str = "15m"
    window_seconds: int = Field(default=180, ge=60, le=600)
    calendar_refresh_seconds: int = Field(default=300, ge=30, le=3600)

    @field_validator("timeframe")
    @classmethod
    def signal_timeframe(cls, value):
        if value not in BAR_DURATIONS:
            raise ValueError("Supported session signal timeframe required")
        return value


class SessionDecisionConfig(SessionWorkerConfig):
    """Prospective diagnostic decisions, independently bounded from trading scans."""

    history_days: int = Field(default=14, ge=2, le=31)
    max_candidates: int = Field(default=12, ge=1, le=32)
    max_decisions_per_poll: int = Field(default=128, ge=1, le=512)


class DailyAcquisitionConfig(BaseModel):
    """Bounded read-only research; pace request starts without blocking the event loop."""

    min_request_interval_seconds: float = Field(default=0.6, ge=0, le=60, allow_inf_nan=False)
    max_symbols: int = Field(default=500, ge=1, le=500)
    max_days: int = Field(default=3660, ge=1, le=3660)
    max_elapsed_seconds: float = Field(default=900, ge=1, le=7200, allow_inf_nan=False)


class DailyPanelWorkerConfig(BaseModel):
    """Opt-in native-daily collection; the frozen protocol owns feed and cohort."""

    model_config = {"extra": "forbid"}

    enabled: bool = False
    protocol_path: Path | None = None
    comparison_protocol_paths: tuple[Path, ...] = Field(default=(), max_length=MAX_DAILY_COMPARISONS)
    poll_seconds: int = Field(default=60, ge=10, le=300, strict=True)
    max_age_seconds: int = Field(default=1200, ge=60, le=3600, strict=True)
    calendar_refresh_seconds: int = Field(default=300, ge=30, le=3600, strict=True)

    @field_validator("protocol_path", mode="before")
    @classmethod
    def explicit_path(cls, value):
        if isinstance(value, str) and not value.strip():
            raise ValueError("Explicit nonempty daily-panel protocol path required")
        return value

    @field_validator("comparison_protocol_paths", mode="before")
    @classmethod
    def explicit_comparison_paths(cls, values):
        if not isinstance(values, (list, tuple)) or any(
            isinstance(value, str) and not value.strip() for value in values
        ):
            raise ValueError("Explicit nonempty daily comparison protocol paths required")
        return values

    @field_validator("comparison_protocol_paths")
    @classmethod
    def unique_comparison_paths(cls, values):
        if len(set(values)) != len(values):
            raise ValueError("Daily comparison protocol paths must be unique")
        return values

    @model_validator(mode="after")
    def bounded_worker(self):
        if self.enabled and self.protocol_path is None:
            raise ValueError("Enabled daily-panel worker requires an explicit protocol path")
        if self.max_age_seconds < self.poll_seconds:
            raise ValueError("Daily-panel freshness must cover its polling interval")
        return self


class AlphaPipelineConfig(BaseModel):
    daily_research: DailyAcquisitionConfig = Field(default_factory=DailyAcquisitionConfig)
    daily_panel: DailyPanelWorkerConfig = Field(default_factory=DailyPanelWorkerConfig)
    observations: SessionObservationConfig = Field(default_factory=SessionObservationConfig)
    decisions: SessionDecisionConfig = Field(default_factory=SessionDecisionConfig)
    minimum_shadow_sessions: int = Field(default=20, ge=1)
    minimum_shadow_decisions: int = Field(default=10, ge=1)
    qualification_max_age_days: int = Field(default=45, ge=1)
    max_probes: int = Field(default=3, ge=0)
    probe_risk_dollars: float = Field(default=100.0, gt=0)
    # Review checkpoint, not a risk bound: the -4R kill rule limits losses. Daily alphas trade ~once per 25-50 sessions.
    probe_term_days: int = Field(default=30, ge=1, le=MAX_PROBE_TERM_DAYS)


class AppConfig(BaseModel):
    alpha_pipeline: AlphaPipelineConfig = Field(default_factory=AlphaPipelineConfig)
    telegram: TelegramConfig = Field(default_factory=TelegramConfig)
    broker_stream: BrokerStreamConfig = Field(default_factory=BrokerStreamConfig)
    environment: RuntimeEnvironment = RuntimeEnvironment.DEVELOPMENT
    portfolio: PortfolioConfig = Field(default_factory=PortfolioConfig)
    contracts: dict[str, ContractConfig] = Field(default_factory=dict)
    universe: UniverseConfig = Field(default_factory=UniverseConfig)
    apriori: AprioriConfig = Field(default_factory=AprioriConfig)
    scan: ScanConfig = Field(default_factory=ScanConfig)
    card_policy: CardPolicyConfig = Field(default_factory=CardPolicyConfig)
    book_sizing: BookSizingConfig = Field(default_factory=BookSizingConfig)
    corporate_actions: CorporateActionsConfig = Field(default_factory=CorporateActionsConfig)
    news: NewsConfig = Field(default_factory=NewsConfig)
    llm_gate: LLMGateConfig = Field(default_factory=LLMGateConfig)
    insider_watch: InsiderWatchConfig = Field(default_factory=InsiderWatchConfig)
    earnings_capture: EarningsCaptureConfig = Field(default_factory=EarningsCaptureConfig)
    filing_veto: FilingVetoConfig = Field(default_factory=FilingVetoConfig)
    release_exit: ReleaseExitConfig = Field(default_factory=ReleaseExitConfig)
    scorecard: ScorecardConfig = Field(default_factory=ScorecardConfig)
    explicit_contracts: tuple[str, ...] | None = None
    risk: RiskConfig = Field(default_factory=RiskConfig)
    strategies: StrategyConfig = Field(default_factory=StrategyConfig)
    scheduler: SchedulerConfig = Field(default_factory=SchedulerConfig)
    regime: RegimeConfig = Field(default_factory=RegimeConfig)
    friction: FrictionConfig = Field(default_factory=FrictionConfig)
    redundancy: RedundancyConfig = Field(default_factory=RedundancyConfig)
    sizing: PositionSizingConfig = Field(default_factory=PositionSizingConfig)
    operations: OperationsConfig = Field(default_factory=OperationsConfig)
    accounting: AccountingConfig = Field(default_factory=AccountingConfig)
    execution: ExecutionConfig = Field(default_factory=ExecutionConfig)
    options: OptionsConfig = Field(default_factory=OptionsConfig)
    telemetry: TelemetryConfig = Field(default_factory=TelemetryConfig)
    pairs: PairsConfig = Field(default_factory=PairsConfig)
    backtest: BacktestConfig = Field(default_factory=BacktestConfig)
    session: SessionConfig = Field(default_factory=SessionConfig)
    trailing_stop: TrailingStopConfig = Field(default_factory=TrailingStopConfig)
    market_data: MarketDataConfig = Field(default_factory=MarketDataConfig)
    database: DatabaseConfig = Field(default_factory=DatabaseConfig)

    # Environment variables
    telegram_bot_token: str | None = None
    telegram_chat_id: str | None = None
    llm_model: str = "openai/gpt-4o"
    openai_api_key: str | None = None
    anthropic_api_key: str | None = None
    gemini_api_key: str | None = None
    finnhub_api_key: str | None = None
    db_name: str = "signals"
    db_path: str | None = None
    db_url: str | None = None

    @property
    def resolved_db_url(self) -> str:
        """Resolve explicit model values only; a bare model never selects a production DB."""
        path = self.db_path or self.database.path
        if path:
            return normalize_db_url(path)
        url = self.db_url or self.database.url
        if url:
            return normalize_db_url(url)
        raise ValueError("Database is not configured. Load runtime settings or inject an isolated database.")

    @property
    def llm_api_key(self) -> str | None:
        if self.llm_model.startswith("anthropic/"):
            return self.anthropic_api_key
        if self.llm_model.startswith(("gemini/", "vertex_ai/")):
            return self.gemini_api_key
        return self.openai_api_key

    @property
    def non_universe_contracts(self) -> list[str]:
        """Instruments configured explicitly under contracts:, i.e. the pre-universe scan set.

        `explicit_contracts` is `None` when an `AppConfig` is built directly (not via
        `load_config`); every configured contract is then treated as explicit, so a
        symbol that also appears in `universe` is never silently dropped.
        """
        explicit = set(self.contracts) if self.explicit_contracts is None else set(self.explicit_contracts)
        universe_only = set(self.universe.symbols) - explicit
        return sorted(k for k in self.contracts if k not in universe_only)

    # Broker Execution Configuration
    execution_mode: str = ExecutionMode.PAPER  # ExecutionMode.PAPER, "tradovate", ExecutionMode.ALPACA, "manual"
    tradovate_api_key: str | None = None
    tradovate_api_secret: str | None = None
    tradovate_username: str | None = None
    tradovate_password: str | None = None
    tradovate_account_id: str | None = None
    tradovate_environment: str = "demo"  # "demo" or "live"
    tradovate_ws_url: str | None = None

    # Alpaca Execution Configuration
    alpaca_api_key: str | None = None
    alpaca_api_secret: str | None = None
    alpaca_base_url: str | None = None
    alpaca_data_feed: str = "iex"
    alpaca_paper: bool = True

    # Market Data & News Feeds
    iex_cloud_api_token: str | None = None

    # Conversational Copilot Configuration
    copilot_chat_enabled: bool = True


def corporate_actions_live(config: AppConfig) -> bool:
    """The capture worker runs only with the feature on and Alpaca data credentials present."""
    return config.corporate_actions.enabled and bool(config.alpaca_api_key and config.alpaca_api_secret)


def news_live(config: AppConfig) -> bool:
    """News context is computed only with the feature on and Alpaca data credentials present."""
    return config.news.enabled and bool(config.alpaca_api_key and config.alpaca_api_secret)


def normalize_db_url(value: str) -> str:
    if "://" not in value:
        return f"sqlite+aiosqlite:///{Path(value).resolve()}"
    if value.startswith("postgresql://"):
        return value.replace("postgresql://", "postgresql+asyncpg://", 1)
    if value.startswith("sqlite://"):
        return value.replace("sqlite://", "sqlite+aiosqlite://", 1)
    return value


def load_config(
    config_path: str | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    env_file: str | Path | None = None,
) -> AppConfig:
    """Load settings at the application boundary; explicit mappings never read local secrets.

    COPILOT_CONFIG selects a separate development/test YAML. COPILOT_ENV_FILE=''
    disables dotenv loading. Environment values, including empty strings, win.
    """
    env = dict(os.environ if environ is None else environ)
    environment = env.get("COPILOT_ENV", RuntimeEnvironment.PRODUCTION)
    selected_env_file = env_file
    if environ is None and selected_env_file is None and environment == RuntimeEnvironment.PRODUCTION:
        selected_env_file = env.get("COPILOT_ENV_FILE", str(WORKSPACE_ROOT / ".envrc"))
    if selected_env_file:
        env = {**load_envrc(selected_env_file), **env}
    if not config_path:
        config_path = env.get("COPILOT_CONFIG")
    if not config_path:
        if environment != RuntimeEnvironment.PRODUCTION:
            raise ValueError("Set COPILOT_CONFIG to a separate configuration for development/test runs.")
        config_path = str(WORKSPACE_ROOT / "config" / "config.yaml")

    cfg_dict: dict[str, Any] = {}
    path = Path(config_path)
    if path.exists():
        with open(path, "r", encoding="utf-8") as f:
            cfg_dict = yaml.safe_load(f) or {}

    # Environment overrides
    telegram_token = env.get("TELEGRAM_BOT_TOKEN")
    telegram_chat = env.get("TELEGRAM_CHAT_ID")
    llm_model = env.get("LLM_MODEL", "openai/gpt-4o")
    openai_key = env.get("OPENAI_API_KEY")
    anthropic_key = env.get("ANTHROPIC_API_KEY")
    gemini_key = env.get("GEMINI_API_KEY")
    finnhub_key = env.get("FINNHUB_API_KEY") or env.get("FINNHUB__API_KEY")
    iex_token = env.get("IEX_CLOUD_API_TOKEN") or env.get("IEX_API_KEY") or env.get("IEX_TOKEN")
    db_cfg = cfg_dict.get("database", {})
    if not isinstance(db_cfg, dict):
        db_cfg = {}

    db_name = env.get("DB_NAME", db_cfg.get("name", "signals"))
    db_filename = db_name if db_name.endswith(".db") else f"{db_name}.db"
    # Explicit environment selection outranks YAML; DB_NAME alone selects a SQLite sandbox.
    explicit_path = env.get("DB_PATH")
    if explicit_path:
        db_url = None
    elif env.get("DATABASE_URL"):
        db_url = env["DATABASE_URL"].strip()
    elif env.get("DB_NAME"):
        explicit_path = str(WORKSPACE_ROOT / "data" / environment / db_filename)
        db_url = None
    else:
        explicit_path = db_cfg.get("path")
        db_url = (
            None
            if explicit_path
            else db_cfg.get("url")
            or (DEFAULT_POSTGRES_DB_URL if environment == RuntimeEnvironment.PRODUCTION else None)
        )
    if environment != RuntimeEnvironment.PRODUCTION and not explicit_path and not db_url:
        raise ValueError("Development/test configuration requires an explicit database.")
    db_path = explicit_path

    execution_mode = env.get("EXECUTION_MODE", ExecutionMode.PAPER).lower()
    tradovate_api_key = env.get("TRADOVATE_API_KEY")
    tradovate_api_secret = env.get("TRADOVATE_API_SECRET")
    tradovate_username = env.get("TRADOVATE_USERNAME")
    tradovate_password = env.get("TRADOVATE_PASSWORD")
    tradovate_account_id = env.get("TRADOVATE_ACCOUNT_ID")
    tradovate_env = env.get("TRADOVATE_ENVIRONMENT", "demo").lower()

    alpaca_api_key = (
        env.get("APCA_API_KEY_ID")
        or env.get("ALPACA_KEY_ID")
        or env.get("ALPACA_API_KEY")
        or env.get("ALPACA_API_KEY_ID")
    )
    alpaca_api_secret = (
        env.get("APCA_API_SECRET_KEY")
        or env.get("ALPACA_SECRET_KEY")
        or env.get("ALPACA_API_SECRET")
        or env.get("ALPACA_API_SECRET_KEY")
    )
    alpaca_base_url = env.get("APCA_API_BASE_URL") or env.get("ALPACA_BASE_URL")
    alpaca_data_feed = env.get("ALPACA_DATA_FEED") or env.get("APCA_DATA_FEED") or "iex"
    market_data_cfg = cfg_dict.get("market_data", {})
    if not isinstance(market_data_cfg, dict):
        market_data_cfg = {}
    if env.get("ALPACA_DATA_FEED") or env.get("APCA_DATA_FEED"):
        market_data_cfg["alpaca_feed"] = alpaca_data_feed
    else:
        market_data_cfg.setdefault("alpaca_feed", alpaca_data_feed)

    if alpaca_base_url:
        alpaca_paper = ExecutionMode.PAPER in alpaca_base_url.lower()
    else:
        alpaca_paper = env.get("ALPACA_PAPER", "true").lower() in ("true", "1", "yes")

    if env.get("PORTFOLIO_CASH"):
        cfg_dict.setdefault("portfolio", {})["cash"] = float(env["PORTFOLIO_CASH"])
    if env.get("MAX_NOTIONAL_EXPOSURE"):
        cfg_dict.setdefault("portfolio", {})["max_notional_exposure"] = float(env["MAX_NOTIONAL_EXPOSURE"])

    tradovate_ws_url = env.get("TRADOVATE_WS_URL")
    redundancy_cfg = cfg_dict.get("redundancy", {})
    if env.get("BROKER_REDUNDANCY_ENABLED"):
        redundancy_cfg["enabled"] = env.get("BROKER_REDUNDANCY_ENABLED", "").lower() in ("true", "1", "yes")
    if env.get("BROKER_FALLBACK_MODE"):
        redundancy_cfg["fallback_mode"] = env.get("BROKER_FALLBACK_MODE", "").lower()

    sizing_cfg = cfg_dict.get("sizing", {})
    if env.get("SIZING_MODE"):
        sizing_cfg["mode"] = env.get("SIZING_MODE", "").lower()
    if env.get("TARGET_RISK_PCT"):
        sizing_cfg["target_risk_pct"] = float(env["TARGET_RISK_PCT"])

    exec_cfg = cfg_dict.get("execution", {})
    strat_dict = cfg_dict.get("strategies", {})
    if env.get("STRATEGY_MODE"):
        strat_dict["mode"] = env.get("STRATEGY_MODE", "").lower()
    if env.get("ACTIVE_STRATEGY"):
        strat_dict["active_strategy"] = env.get("ACTIVE_STRATEGY", "").lower()
    if env.get("ACTIVE_STRATEGIES"):
        strat_dict["active_strategies"] = [
            s.strip().lower() for s in env.get("ACTIVE_STRATEGIES", "").split(",") if s.strip()
        ]
    if env.get("CONFLICT_RESOLUTION"):
        strat_dict["conflict_resolution"] = env.get("CONFLICT_RESOLUTION", "").lower()

    trend_cfg = strat_dict.get("trend_pullback", {})
    squeeze_cfg = strat_dict.get("squeeze_breakout", {})
    strat_kwargs: dict[str, Any] = {
        "trend_pullback": TrendPullbackConfig(**trend_cfg) if isinstance(trend_cfg, dict) else trend_cfg,
        "squeeze_breakout": SqueezeBreakoutConfig(**squeeze_cfg) if isinstance(squeeze_cfg, dict) else squeeze_cfg,
    }
    for field in ("mode", "active_strategy", "active_strategies", "conflict_resolution", "strategy_allocations"):
        if field in strat_dict:
            strat_kwargs[field] = strat_dict[field]

    strategies_config = StrategyConfig(**strat_kwargs)

    universe = UniverseConfig(**(cfg_dict.get("universe") or {}))
    explicit_contracts = dict(cfg_dict.get("contracts", {}))
    contract_documents = {**universe.contract_documents(), **explicit_contracts}  # explicit wins
    portfolio_dict = dict(cfg_dict.get("portfolio", {}))
    groups = {k: list(v) for k, v in dict(portfolio_dict.get("correlation_groups", DEFAULT_CORRELATION_GROUPS)).items()}
    for name, members in universe.sector_groups().items():
        groups[name] = sorted(set(groups.get(name, [])) | set(members))
    portfolio_dict["correlation_groups"] = groups

    config = AppConfig(
        alpha_pipeline=AlphaPipelineConfig(**cfg_dict.get("alpha_pipeline", {})),
        telegram=TelegramConfig(**cfg_dict.get("telegram", {})),
        environment=RuntimeEnvironment(environment),
        broker_stream=BrokerStreamConfig(**cfg_dict.get("broker_stream", {})),
        portfolio=PortfolioConfig(**portfolio_dict),
        contracts={k: ContractConfig(**v) for k, v in contract_documents.items()},
        universe=universe,
        scan=ScanConfig(**(cfg_dict.get("scan") or {})),
        card_policy=CardPolicyConfig(**(cfg_dict.get("card_policy") or {})),
        book_sizing=BookSizingConfig(**(cfg_dict.get("book_sizing") or {})),
        corporate_actions=CorporateActionsConfig(**(cfg_dict.get("corporate_actions") or {})),
        apriori=AprioriConfig(**(cfg_dict.get("apriori") or {})),
        news=NewsConfig(**(cfg_dict.get("news") or {})),
        llm_gate=LLMGateConfig(**(cfg_dict.get("llm_gate") or {})),
        insider_watch=InsiderWatchConfig(**(cfg_dict.get("insider_watch") or {})),
        earnings_capture=EarningsCaptureConfig(**(cfg_dict.get("earnings_capture") or {})),
        filing_veto=FilingVetoConfig(**(cfg_dict.get("filing_veto") or {})),
        release_exit=ReleaseExitConfig(**(cfg_dict.get("release_exit") or {})),
        scorecard=ScorecardConfig(**(cfg_dict.get("scorecard") or {})),
        explicit_contracts=tuple(explicit_contracts),
        risk=RiskConfig(**cfg_dict.get("risk", {})),
        strategies=strategies_config,
        scheduler=SchedulerConfig(**cfg_dict.get("scheduler", {})),
        regime=RegimeConfig(**cfg_dict.get("regime", {})),
        friction=FrictionConfig(**cfg_dict.get("friction", {})),
        redundancy=RedundancyConfig(**redundancy_cfg),
        sizing=PositionSizingConfig(**sizing_cfg),
        operations=OperationsConfig(**cfg_dict.get("operations", {})),
        accounting=AccountingConfig(**cfg_dict.get("accounting", {})),
        execution=ExecutionConfig(**exec_cfg),
        options=OptionsConfig(**cfg_dict.get("options", {})),
        telemetry=TelemetryConfig(**cfg_dict.get("telemetry", {})),
        pairs=PairsConfig(**cfg_dict.get("pairs", {})),
        backtest=BacktestConfig(**cfg_dict.get("backtest", {})),
        trailing_stop=TrailingStopConfig(**cfg_dict.get("trailing_stop", {})),
        market_data=MarketDataConfig(**market_data_cfg),
        database=DatabaseConfig(
            name=db_name,
            path=explicit_path,
            url=db_url,
            pool_size=int(db_cfg.get("pool_size", DEFAULT_DB_POOL_SIZE)),
            max_overflow=int(db_cfg.get("max_overflow", DEFAULT_DB_MAX_OVERFLOW)),
            pool_timeout=float(db_cfg.get("pool_timeout", DEFAULT_DB_POOL_TIMEOUT)),
            pool_recycle=int(db_cfg.get("pool_recycle", DEFAULT_DB_POOL_RECYCLE)),
            echo=bool(db_cfg.get("echo", DEFAULT_DB_ECHO)),
            max_retries=int(db_cfg.get("max_retries", DEFAULT_DB_MAX_RETRIES)),
            retry_delay=float(db_cfg.get("retry_delay", DEFAULT_DB_RETRY_DELAY)),
        ),
        telegram_bot_token=telegram_token
        if environment != RuntimeEnvironment.TEST and telegram_token and "your_" not in telegram_token
        else None,
        telegram_chat_id=telegram_chat
        if environment != RuntimeEnvironment.TEST and telegram_chat and "your_" not in telegram_chat
        else None,
        llm_model=llm_model,
        openai_api_key=openai_key,
        anthropic_api_key=anthropic_key,
        gemini_api_key=gemini_key,
        finnhub_api_key=finnhub_key,
        iex_cloud_api_token=iex_token,
        db_name=db_name,
        db_path=db_path,
        db_url=db_url,
        execution_mode=execution_mode,
        tradovate_api_key=tradovate_api_key,
        tradovate_api_secret=tradovate_api_secret,
        tradovate_username=tradovate_username,
        tradovate_password=tradovate_password,
        tradovate_account_id=tradovate_account_id,
        tradovate_environment=tradovate_env,
        tradovate_ws_url=tradovate_ws_url,
        alpaca_api_key=alpaca_api_key,
        alpaca_api_secret=alpaca_api_secret,
        alpaca_base_url=alpaca_base_url,
        alpaca_data_feed=alpaca_data_feed,
        alpaca_paper=alpaca_paper,
    )
    if config.execution.auto_entry_catalog and config.execution.auto_entry != "paper":
        # Inert, not an error: ``auto_entry_marker`` marks nothing unless ``auto_entry_active``, so
        # ``auto_entry: "off"`` alone is the off-switch and the daemon still starts.
        _logger.warning(
            "auto_entry_catalog_inert: execution.auto_entry_catalog is set but execution.auto_entry mode=%s; "
            "no catalog card is auto-entered",
            config.execution.auto_entry,
        )
    if config.execution.auto_entry == "paper":
        if execution_mode == ExecutionMode.ALPACA and not alpaca_paper:
            raise ValueError("execution.auto_entry: paper is refused on a live Alpaca account; set it to off")
        if config.execution.native_entry_lifetime != "session":
            raise ValueError(
                "execution.auto_entry: paper requires execution.native_entry_lifetime: session "
                "(an auto entry must never rest as an untimed GTC order)"
            )
    return config
