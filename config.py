"""
Configuration for MoneyTalks — Polymarket Copy Trading Engine.
All tunable parameters live here.
"""

from dataclasses import dataclass, field
from typing import Dict, List
import os
import json
from pathlib import Path

# ─── Paths ────────────────────────────────────────────────────────────────────
DATA_DIR = Path(__file__).parent / "data"
BASKETS_DIR = DATA_DIR / "baskets"
PAPER_TRADES_DIR = DATA_DIR / "paper_trades"
LOGS_DIR = DATA_DIR / "logs"

for d in (DATA_DIR, BASKETS_DIR, PAPER_TRADES_DIR, LOGS_DIR):
    d.mkdir(parents=True, exist_ok=True)


# ─── Polymarket API ──────────────────────────────────────────────────────────
POLYMARKET_GRAPHQL_ENDPOINT = "https://gamma-api.polymarket.com"
POLYMARKET_CLOB_ENDPOINT = "https://clob.polymarket.com"
POLYMARKET_STRAPI_ENDPOINT = "https://strapi-matic.polymarket.com"

# Rate limiting
API_RATE_LIMIT_PER_SEC = 5
API_RETRY_ATTEMPTS = 3
API_RETRY_BACKOFF = 2.0  # seconds


# ─── Topic Taxonomies ────────────────────────────────────────────────────────
# Maps topic slugs to keyword lists used to filter Polymarket markets.
TOPIC_KEYWORDS: Dict[str, List[str]] = {
    "geopolitics": [
        "war", "conflict", "nato", "russia", "ukraine", "china", "taiwan",
        "iran", "israel", "sanctions", "military", "invasion", "ceasefire",
        "treaty", "diplomacy", "nuclear", "missile", "troops",
        "territory", "annex", "occupation", "alliance",
    ],
    "us_politics": [
        "president", "senate", "congress", "election", "democrat",
        "republican", "biden", "trump", "primary", "nominee",
        "impeach", "scotus", "supreme court", "governor", "poll",
    ],
    "crypto": [
        "bitcoin", "ethereum", "btc", "eth", "crypto", "defi",
        "stablecoin", "sec", "etf", "halving", "mining", "solana",
        "layer 2", "nft", "memecoin",
    ],
    "economics": [
        "fed", "interest rate", "inflation", "gdp", "recession",
        "unemployment", "cpi", "fomc", "treasury", "tariff",
        "trade deficit", "stimulus", "debt ceiling",
    ],
    "tech": [
        "ai", "artificial intelligence", "openai", "google", "apple",
        "meta", "microsoft", "antitrust", "regulation", "chip",
        "semiconductor", "spacex", "launch",
    ],
}


@dataclass
class WalletFilterConfig:
    """Thresholds for filtering wallets into a basket."""

    # ── Age ────────────────────────────────────────────────────────────────
    min_wallet_age_days: int = 180  # 6 months

    # ── Bot detection ──────────────────────────────────────────────────────
    max_trades_per_day_avg: float = 50.0  # above this → likely a bot
    min_avg_trade_size_usd: float = 5.0   # micro-trade filter
    max_unique_markets_per_day: int = 30   # spread-bots

    # ── Activity ───────────────────────────────────────────────────────────
    min_total_trades: int = 20             # need enough history
    min_topic_trades: int = 5              # must have trades in the topic

    # ── Win-rate weighting ─────────────────────────────────────────────────
    #    composite = w_7d * wr_7d + w_30d * wr_30d + w_all * wr_all
    win_rate_weight_7d: float = 0.50
    win_rate_weight_30d: float = 0.30
    win_rate_weight_alltime: float = 0.20
    min_composite_win_rate: float = 0.55   # floor to enter basket

    # ── Alpha (avg entry vs. final price) ──────────────────────────────────
    #    alpha = avg(final_price - entry_price) for winning positions
    min_avg_alpha: float = 0.05            # at least 5 cents edge

    # ── Copycat cluster detection ──────────────────────────────────────────
    #    If two wallets have > this % of identical trades
    #    (same market, same side, within 60 s), they're in a cluster.
    copycat_similarity_threshold: float = 0.70
    copycat_time_window_sec: int = 60

    # ── Basket size ────────────────────────────────────────────────────────
    max_basket_size: int = 25
    min_basket_size: int = 5


@dataclass
class SignalConfig:
    """Parameters for the consensus signal engine."""

    # ── Consensus ──────────────────────────────────────────────────────────
    consensus_threshold: float = 0.80      # 80 %+ of basket on same side

    # ── Price-band clustering ──────────────────────────────────────────────
    #    All basket entries must be within this band (absolute cents).
    max_entry_price_spread: float = 0.05   # 5 cents

    # ── Spread / value check ──────────────────────────────────────────────
    #    Only trigger if the current market price still leaves room.
    max_current_price: float = 0.85        # don't buy above 85 ¢
    min_current_price: float = 0.10        # avoid penny-flip noise

    # ── Timing ─────────────────────────────────────────────────────────────
    signal_lookback_hours: int = 24        # only consider entries < 24 h old
    min_entries_for_signal: int = 4        # absolute floor for consensus count
    cooldown_minutes: int = 30             # don't re-signal the same market


@dataclass
class PaperTradingConfig:
    """Paper-trading engine settings."""

    starting_balance_usd: float = 1_000.0
    max_position_pct: float = 0.10         # max 10 % of balance per trade
    slippage_bps: int = 50                 # 0.5 % simulated slippage
    log_every_n_seconds: int = 300         # portfolio snapshot interval


@dataclass
class AppConfig:
    """Top-level config aggregating everything."""
    wallet_filter: WalletFilterConfig = field(default_factory=WalletFilterConfig)
    signal: SignalConfig = field(default_factory=SignalConfig)
    paper_trading: PaperTradingConfig = field(default_factory=PaperTradingConfig)
    topic: str = "geopolitics"
    scan_interval_seconds: int = 120       # how often the main loop runs

    def save(self, path: Path | None = None):
        path = path or DATA_DIR / "config_snapshot.json"
        import dataclasses
        path.write_text(json.dumps(dataclasses.asdict(self), indent=2))

    @classmethod
    def load(cls, path: Path | None = None) -> "AppConfig":
        path = path or DATA_DIR / "config_snapshot.json"
        if path.exists():
            data = json.loads(path.read_text())
            return cls(
                wallet_filter=WalletFilterConfig(**data.get("wallet_filter", {})),
                signal=SignalConfig(**data.get("signal", {})),
                paper_trading=PaperTradingConfig(**data.get("paper_trading", {})),
                topic=data.get("topic", "geopolitics"),
                scan_interval_seconds=data.get("scan_interval_seconds", 120),
            )
        return cls()
