"""
Signal Engine — watches basket wallets for consensus and emits trade signals.

Logic:
  1. Poll recent activity for every wallet in the basket
  2. Group new entries by market + outcome
  3. Fire a signal when:
     a) ≥ consensus_threshold of the basket is on the same side
     b) Their entry prices are within a tight band
     c) The current market price still has room (spread isn't cooked)
  4. Respect cooldowns to avoid duplicate signals
"""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

from config import SignalConfig
from polymarket_api import PolymarketClient, get_client

logger = logging.getLogger(__name__)


# ── Data Structures ──────────────────────────────────────────────────────────

@dataclass
class WalletEntry:
    """A single recent position entry by a basket wallet."""
    address: str
    market_id: str
    market_slug: str
    side: str          # "YES" or "NO"
    price: float       # entry price 0-1
    size: float        # USD
    timestamp: datetime


@dataclass
class Signal:
    """A consensus-based trade signal."""
    market_id: str
    market_slug: str
    side: str
    consensus_pct: float         # fraction of basket aligned
    n_wallets: int               # how many basket wallets entered
    avg_entry_price: float       # mean entry across basket
    entry_price_spread: float    # max-min entry price
    current_price: float         # live market price when signal fired
    upside: float                # 1.0 - current_price (for YES side)
    timestamp: datetime = field(default_factory=lambda: datetime.now(tz=timezone.utc))
    paper_action: str = "BUY"

    def __str__(self):
        return (
            f"[SIGNAL] {self.side} on {self.market_slug} | "
            f"consensus={self.consensus_pct:.0%} ({self.n_wallets} wallets) | "
            f"avg_entry={self.avg_entry_price:.3f}  spread={self.entry_price_spread:.3f} | "
            f"current={self.current_price:.3f}  upside={self.upside:.3f}"
        )


# ── Signal Engine ────────────────────────────────────────────────────────────

class SignalEngine:
    """Monitors basket wallet activity and emits consensus signals."""

    def __init__(self, basket_addresses: List[str], cfg: SignalConfig):
        self.basket = [a.lower() for a in basket_addresses]
        self.cfg = cfg
        self._cooldowns: Dict[str, datetime] = {}  # market_id → last signal time
        self._emitted: List[Signal] = []

    # ── Fetch recent entries ──────────────────────────────────────────────

    async def _fetch_recent_entries(self, client: PolymarketClient) -> List[WalletEntry]:
        """Poll recent activity for all basket wallets."""
        cutoff = datetime.now(tz=timezone.utc) - timedelta(hours=self.cfg.signal_lookback_hours)
        entries: List[WalletEntry] = []
        sem = asyncio.Semaphore(10)

        async def _fetch_one(addr: str):
            async with sem:
                raw = await client.get_wallet_activity(addr, limit=100)
                for item in raw:
                    ts = _parse_ts(item)
                    if ts is None or ts < cutoff:
                        continue

                    market_id = str(item.get("conditionId") or item.get("condition_id") or item.get("market") or "")
                    side = str(item.get("side") or item.get("outcome") or "YES").upper()
                    price = _safe_float(item.get("price") or item.get("avgPrice") or item.get("avg_price"), 0.5)
                    size = _safe_float(item.get("size") or item.get("amount") or item.get("value"), 0.0)
                    slug = str(item.get("slug") or item.get("market_slug") or "")

                    # Only count entries (buys), not sells/exits
                    action = str(item.get("type") or item.get("action") or "buy").lower()
                    if action in ("sell", "exit", "redeem"):
                        continue

                    entries.append(WalletEntry(
                        address=addr,
                        market_id=market_id,
                        market_slug=slug,
                        side=side,
                        price=price,
                        size=size,
                        timestamp=ts,
                    ))

        await asyncio.gather(*[_fetch_one(a) for a in self.basket])
        return entries

    # ── Consensus check ──────────────────────────────────────────────────

    def _group_by_market_side(
        self, entries: List[WalletEntry]
    ) -> Dict[Tuple[str, str], List[WalletEntry]]:
        """Group entries by (market_id, side), deduplicating per wallet."""
        groups: Dict[Tuple[str, str], Dict[str, WalletEntry]] = defaultdict(dict)
        for e in entries:
            key = (e.market_id, e.side)
            # Keep latest entry per wallet per market-side
            existing = groups[key].get(e.address)
            if existing is None or e.timestamp > existing.timestamp:
                groups[key][e.address] = e
        return {k: list(v.values()) for k, v in groups.items()}

    def _is_on_cooldown(self, market_id: str) -> bool:
        last = self._cooldowns.get(market_id)
        if last is None:
            return False
        return (datetime.now(tz=timezone.utc) - last).total_seconds() < self.cfg.cooldown_minutes * 60

    # ── Core signal evaluation ───────────────────────────────────────────

    async def evaluate(self) -> List[Signal]:
        """Run one evaluation cycle. Returns any new signals."""
        client = await get_client()
        entries = await self._fetch_recent_entries(client)

        if not entries:
            logger.debug("No recent basket entries found")
            return []

        groups = self._group_by_market_side(entries)
        signals: List[Signal] = []
        basket_size = len(self.basket)

        for (market_id, side), wallet_entries in groups.items():
            n_wallets = len(wallet_entries)
            consensus_pct = n_wallets / basket_size

            # ① Consensus threshold
            if consensus_pct < self.cfg.consensus_threshold:
                continue

            if n_wallets < self.cfg.min_entries_for_signal:
                continue

            # ② Cooldown
            if self._is_on_cooldown(market_id):
                logger.debug("Market %s on cooldown, skipping", market_id)
                continue

            # ③ Price band check
            prices = [e.price for e in wallet_entries]
            avg_price = sum(prices) / len(prices)
            price_spread = max(prices) - min(prices)

            if price_spread > self.cfg.max_entry_price_spread:
                logger.info(
                    "Market %s: price spread %.3f > %.3f, skipping",
                    market_id, price_spread, self.cfg.max_entry_price_spread,
                )
                continue

            # ④ Check current market price (spread not cooked)
            slug = wallet_entries[0].market_slug
            try:
                # Try to get a token_id from market data
                market_data = await client.get_market(market_id)
                tokens = market_data.get("tokens", market_data.get("clobTokenIds", []))
                if isinstance(tokens, list) and tokens:
                    # Pick the token matching our side
                    token_id = None
                    for tok in tokens:
                        if isinstance(tok, dict):
                            if tok.get("outcome", "").upper() == side:
                                token_id = tok.get("token_id")
                                break
                        elif isinstance(tok, str):
                            token_id = tok
                            break
                    if token_id:
                        current_price = await client.get_price(token_id)
                    else:
                        current_price = avg_price  # fallback
                else:
                    current_price = avg_price
            except Exception:
                logger.warning("Could not fetch live price for %s, using avg entry", market_id)
                current_price = avg_price

            if current_price > self.cfg.max_current_price:
                logger.info(
                    "Market %s (%s): price %.3f > %.3f (already cooked), skipping",
                    market_id, side, current_price, self.cfg.max_current_price,
                )
                continue

            if current_price < self.cfg.min_current_price:
                logger.info(
                    "Market %s (%s): price %.3f < %.3f (penny-flip), skipping",
                    market_id, side, current_price, self.cfg.min_current_price,
                )
                continue

            # ✅ Signal fires
            upside = (1.0 - current_price) if side == "YES" else current_price
            signal = Signal(
                market_id=market_id,
                market_slug=slug or market_id[:16],
                side=side,
                consensus_pct=consensus_pct,
                n_wallets=n_wallets,
                avg_entry_price=avg_price,
                entry_price_spread=price_spread,
                current_price=current_price,
                upside=upside,
            )

            signals.append(signal)
            self._cooldowns[market_id] = datetime.now(tz=timezone.utc)
            self._emitted.append(signal)
            logger.info(str(signal))

        return signals

    @property
    def signal_history(self) -> List[Signal]:
        return list(self._emitted)


# ── Helpers ──────────────────────────────────────────────────────────────────

def _parse_ts(item: Dict) -> Optional[datetime]:
    raw = item.get("timestamp") or item.get("createdAt") or item.get("created_at")
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        ts = raw if raw < 1e12 else raw / 1000
        return datetime.fromtimestamp(ts, tz=timezone.utc)
    if isinstance(raw, str):
        for fmt in ("%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%SZ"):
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
