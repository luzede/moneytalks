"""
Wallet Analyzer — scores individual wallets against the filter criteria.

Responsibilities:
  1. Parse raw trade / position data into a WalletProfile
  2. Compute win rates (7-day, 30-day, all-time) and composite score
  3. Compute avg alpha (entry price vs. final resolution price)
  4. Bot detection heuristics
  5. Age check
"""

from __future__ import annotations

import logging
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from config import WalletFilterConfig

logger = logging.getLogger(__name__)

# ── Helpers ────────────────────────────────────────────────────────────────────

def _ts(raw: Any) -> Optional[datetime]:
    """Parse a timestamp from various Polymarket formats."""
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        # epoch seconds or milliseconds
        ts = raw if raw < 1e12 else raw / 1000
        return datetime.fromtimestamp(ts, tz=timezone.utc)
    if isinstance(raw, str):
        for fmt in ("%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%d"):
            try:
                return datetime.strptime(raw, fmt).replace(tzinfo=timezone.utc)
            except ValueError:
                continue
    return None


def _safe_float(val: Any, default: float = 0.0) -> float:
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


# ── Data Structures ───────────────────────────────────────────────────────────

@dataclass
class Trade:
    """Normalised trade record."""
    market_id: str
    market_slug: str
    side: str               # "YES" or "NO"
    price: float             # entry price 0-1
    size: float              # USD notional
    timestamp: datetime
    outcome: Optional[str] = None      # "YES" / "NO" / None (unresolved)
    resolution_price: Optional[float] = None  # 1.0 or 0.0 after resolution


@dataclass
class WalletProfile:
    """Aggregated profile for a single wallet."""
    address: str
    first_trade_ts: Optional[datetime] = None
    trades: List[Trade] = field(default_factory=list)

    # ── Computed fields (populated by analyze()) ──────────────────────────
    total_trades: int = 0
    topic_trades: int = 0
    age_days: int = 0

    avg_trades_per_day: float = 0.0
    avg_trade_size: float = 0.0
    unique_markets_per_day: float = 0.0

    win_rate_7d: float = 0.0
    win_rate_30d: float = 0.0
    win_rate_alltime: float = 0.0
    composite_win_rate: float = 0.0

    avg_alpha: float = 0.0        # avg(resolution_price - entry_price) on wins
    total_pnl: float = 0.0

    is_bot: bool = False
    passes_filters: bool = False
    rejection_reasons: List[str] = field(default_factory=list)


# ── Core Analysis ────────────────────────────────────────────────────────────

def _parse_trades(raw_activity: List[Dict], topic_market_ids: set[str] | None = None) -> Tuple[List[Trade], int]:
    """Convert raw API activity into Trade objects.

    Returns (all_trades, topic_trade_count).
    """
    trades: List[Trade] = []
    topic_count = 0

    for entry in raw_activity:
        ts = _ts(entry.get("timestamp") or entry.get("createdAt") or entry.get("created_at"))
        if ts is None:
            continue

        market_id = str(entry.get("conditionId") or entry.get("condition_id") or entry.get("market") or "")
        slug = str(entry.get("slug") or entry.get("market_slug") or "")
        side = str(entry.get("side") or entry.get("outcome") or "YES").upper()
        price = _safe_float(entry.get("price") or entry.get("avgPrice") or entry.get("avg_price"), 0.5)
        size = _safe_float(entry.get("size") or entry.get("amount") or entry.get("value"), 0.0)

        # Resolution info (if market is settled)
        outcome = entry.get("resolution") or entry.get("resolved_outcome")
        res_price = None
        if outcome is not None:
            outcome = str(outcome).upper()
            res_price = 1.0 if outcome == side else 0.0

        t = Trade(
            market_id=market_id,
            market_slug=slug,
            side=side,
            price=price,
            size=size,
            timestamp=ts,
            outcome=outcome,
            resolution_price=res_price,
        )
        trades.append(t)

        if topic_market_ids and market_id in topic_market_ids:
            topic_count += 1

    trades.sort(key=lambda x: x.timestamp)
    return trades, topic_count


def _win_rate_in_window(trades: List[Trade], days: int | None = None) -> float:
    """Compute win rate for resolved trades within a time window."""
    now = datetime.now(tz=timezone.utc)
    resolved = [
        t for t in trades
        if t.resolution_price is not None
        and (days is None or (now - t.timestamp).days <= days)
    ]
    if not resolved:
        return 0.0
    wins = sum(1 for t in resolved if t.resolution_price == 1.0)
    return wins / len(resolved)


def _avg_alpha(trades: List[Trade]) -> float:
    """Average edge: how much better than entry price did winning trades resolve."""
    winning = [t for t in trades if t.resolution_price == 1.0]
    if not winning:
        return 0.0
    return sum((1.0 - t.price) for t in winning) / len(winning)


def _detect_bot(profile: WalletProfile, cfg: WalletFilterConfig) -> Tuple[bool, List[str]]:
    """Apply bot-detection heuristics. Return (is_bot, reasons)."""
    reasons: List[str] = []

    if profile.avg_trades_per_day > cfg.max_trades_per_day_avg:
        reasons.append(f"avg_trades/day={profile.avg_trades_per_day:.1f} > {cfg.max_trades_per_day_avg}")

    if profile.avg_trade_size < cfg.min_avg_trade_size_usd and profile.total_trades > 0:
        reasons.append(f"avg_trade_size=${profile.avg_trade_size:.2f} < ${cfg.min_avg_trade_size_usd}")

    if profile.unique_markets_per_day > cfg.max_unique_markets_per_day:
        reasons.append(f"markets/day={profile.unique_markets_per_day:.1f} > {cfg.max_unique_markets_per_day}")

    return bool(reasons), reasons


def analyze_wallet(
    address: str,
    raw_activity: List[Dict],
    cfg: WalletFilterConfig,
    topic_market_ids: set[str] | None = None,
) -> WalletProfile:
    """Build a full WalletProfile from raw API data and run all filters."""

    profile = WalletProfile(address=address)
    trades, topic_count = _parse_trades(raw_activity, topic_market_ids)
    profile.trades = trades
    profile.total_trades = len(trades)
    profile.topic_trades = topic_count

    if not trades:
        profile.rejection_reasons.append("no_trades")
        return profile

    # ── Age ────────────────────────────────────────────────────────────────
    profile.first_trade_ts = trades[0].timestamp
    now = datetime.now(tz=timezone.utc)
    profile.age_days = (now - profile.first_trade_ts).days

    # ── Activity stats ─────────────────────────────────────────────────────
    span_days = max(profile.age_days, 1)
    profile.avg_trades_per_day = profile.total_trades / span_days
    profile.avg_trade_size = (
        sum(t.size for t in trades) / profile.total_trades if profile.total_trades else 0
    )

    # Unique markets per day
    by_day: Dict[str, set] = defaultdict(set)
    for t in trades:
        by_day[t.timestamp.strftime("%Y-%m-%d")].add(t.market_id)
    profile.unique_markets_per_day = (
        sum(len(v) for v in by_day.values()) / max(len(by_day), 1)
    )

    # ── Win rates ──────────────────────────────────────────────────────────
    profile.win_rate_7d = _win_rate_in_window(trades, days=7)
    profile.win_rate_30d = _win_rate_in_window(trades, days=30)
    profile.win_rate_alltime = _win_rate_in_window(trades, days=None)
    profile.composite_win_rate = (
        cfg.win_rate_weight_7d * profile.win_rate_7d
        + cfg.win_rate_weight_30d * profile.win_rate_30d
        + cfg.win_rate_weight_alltime * profile.win_rate_alltime
    )

    # ── Alpha ──────────────────────────────────────────────────────────────
    profile.avg_alpha = _avg_alpha(trades)

    # ── PnL ────────────────────────────────────────────────────────────────
    for t in trades:
        if t.resolution_price is not None:
            profile.total_pnl += (t.resolution_price - t.price) * t.size

    # ── Bot detection ──────────────────────────────────────────────────────
    profile.is_bot, bot_reasons = _detect_bot(profile, cfg)

    # ── Final filter pass ──────────────────────────────────────────────────
    reasons: List[str] = list(bot_reasons)

    if profile.age_days < cfg.min_wallet_age_days:
        reasons.append(f"too_young: {profile.age_days}d < {cfg.min_wallet_age_days}d")

    if profile.total_trades < cfg.min_total_trades:
        reasons.append(f"too_few_trades: {profile.total_trades} < {cfg.min_total_trades}")

    if topic_market_ids and profile.topic_trades < cfg.min_topic_trades:
        reasons.append(f"too_few_topic_trades: {profile.topic_trades} < {cfg.min_topic_trades}")

    if profile.composite_win_rate < cfg.min_composite_win_rate:
        reasons.append(f"low_win_rate: {profile.composite_win_rate:.2f} < {cfg.min_composite_win_rate}")

    if profile.avg_alpha < cfg.min_avg_alpha:
        reasons.append(f"low_alpha: {profile.avg_alpha:.3f} < {cfg.min_avg_alpha}")

    if profile.is_bot:
        reasons.append("bot_detected")

    profile.rejection_reasons = reasons
    profile.passes_filters = len(reasons) == 0
    return profile
