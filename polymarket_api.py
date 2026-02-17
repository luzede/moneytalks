"""
Polymarket API client — wraps the Gamma API, CLOB API, and on-chain data
into a clean async interface used by the rest of the engine.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import httpx

from config import (
    API_RATE_LIMIT_PER_SEC,
    API_RETRY_ATTEMPTS,
    API_RETRY_BACKOFF,
    POLYMARKET_CLOB_ENDPOINT,
    POLYMARKET_GRAPHQL_ENDPOINT,
)

logger = logging.getLogger(__name__)


class RateLimiter:
    """Simple token-bucket rate limiter."""

    def __init__(self, calls_per_second: int = API_RATE_LIMIT_PER_SEC):
        self._interval = 1.0 / calls_per_second
        self._last_call = 0.0
        self._lock = asyncio.Lock()

    async def acquire(self):
        async with self._lock:
            now = time.monotonic()
            wait = self._interval - (now - self._last_call)
            if wait > 0:
                await asyncio.sleep(wait)
            self._last_call = time.monotonic()


class PolymarketClient:
    """Async client for Polymarket's public APIs."""

    def __init__(self):
        self._http = httpx.AsyncClient(timeout=30, follow_redirects=True)
        self._limiter = RateLimiter()

    async def close(self):
        await self._http.aclose()

    # ── Low-level request helper ────────────────────────────────────────────
    async def _get(self, url: str, params: Dict[str, Any] | None = None) -> Any:
        for attempt in range(1, API_RETRY_ATTEMPTS + 1):
            await self._limiter.acquire()
            try:
                resp = await self._http.get(url, params=params)
                resp.raise_for_status()
                return resp.json()
            except (httpx.HTTPStatusError, httpx.TransportError) as exc:
                logger.warning("API error (attempt %d/%d): %s", attempt, API_RETRY_ATTEMPTS, exc)
                if attempt < API_RETRY_ATTEMPTS:
                    await asyncio.sleep(API_RETRY_BACKOFF * attempt)
        raise RuntimeError(f"Failed after {API_RETRY_ATTEMPTS} retries: {url}")

    # ── Markets ─────────────────────────────────────────────────────────────
    async def get_markets(
        self,
        limit: int = 100,
        offset: int = 0,
        active: bool = True,
        closed: bool = False,
    ) -> List[Dict]:
        """Fetch markets from the Gamma API."""
        params: Dict[str, Any] = {"limit": limit, "offset": offset}
        if active:
            params["active"] = "true"
        if closed:
            params["closed"] = "true"
        data = await self._get(f"{POLYMARKET_GRAPHQL_ENDPOINT}/markets", params=params)
        return data if isinstance(data, list) else data.get("data", data.get("markets", []))

    async def get_all_markets(self, active: bool = True, closed: bool = False) -> List[Dict]:
        """Paginate through all markets."""
        all_markets: List[Dict] = []
        offset = 0
        while True:
            batch = await self.get_markets(limit=100, offset=offset, active=active, closed=closed)
            if not batch:
                break
            all_markets.extend(batch)
            offset += len(batch)
            if len(batch) < 100:
                break
        return all_markets

    async def get_market(self, condition_id: str) -> Dict:
        """Fetch a single market by condition ID."""
        return await self._get(f"{POLYMARKET_GRAPHQL_ENDPOINT}/markets/{condition_id}")

    # ── CLOB (order book) ──────────────────────────────────────────────────
    async def get_orderbook(self, token_id: str) -> Dict:
        """Fetch the current order book for a token."""
        return await self._get(f"{POLYMARKET_CLOB_ENDPOINT}/book", params={"token_id": token_id})

    async def get_midpoint(self, token_id: str) -> float:
        """Return the midpoint price for a token (0-1)."""
        data = await self._get(f"{POLYMARKET_CLOB_ENDPOINT}/midpoint", params={"token_id": token_id})
        return float(data.get("mid", 0.5))

    async def get_spread(self, token_id: str) -> Dict[str, float]:
        """Return best bid, best ask, and spread."""
        data = await self._get(f"{POLYMARKET_CLOB_ENDPOINT}/spread", params={"token_id": token_id})
        return {
            "bid": float(data.get("bid", 0)),
            "ask": float(data.get("ask", 0)),
            "spread": float(data.get("spread", 1)),
        }

    async def get_price(self, token_id: str) -> float:
        """Get last traded / mid price."""
        data = await self._get(f"{POLYMARKET_CLOB_ENDPOINT}/price", params={"token_id": token_id})
        return float(data.get("price", 0.5))

    # ── Trade / position history (on-chain + indexed) ──────────────────────
    async def get_trades_for_market(
        self,
        condition_id: str,
        limit: int = 500,
        before_ts: Optional[int] = None,
    ) -> List[Dict]:
        """Fetch recent trades for a market. Returns list of trade dicts."""
        params: Dict[str, Any] = {"market": condition_id, "limit": limit}
        if before_ts:
            params["before"] = before_ts
        try:
            return await self._get(f"{POLYMARKET_CLOB_ENDPOINT}/trades", params=params)
        except Exception:
            logger.warning("Trade fetch failed for %s, returning empty", condition_id)
            return []

    async def get_wallet_positions(self, address: str) -> List[Dict]:
        """Fetch open + closed positions for a wallet address.

        Polymarket's public Gamma API exposes user activity.  We merge
        what we can from /positions and /activity endpoints.
        """
        try:
            data = await self._get(
                f"{POLYMARKET_GRAPHQL_ENDPOINT}/positions",
                params={"user": address.lower()},
            )
            return data if isinstance(data, list) else []
        except Exception:
            logger.warning("Position fetch failed for %s", address)
            return []

    async def get_wallet_activity(
        self, address: str, limit: int = 500
    ) -> List[Dict]:
        """Fetch trade-level activity for a wallet."""
        try:
            data = await self._get(
                f"{POLYMARKET_GRAPHQL_ENDPOINT}/activity",
                params={"user": address.lower(), "limit": limit},
            )
            return data if isinstance(data, list) else []
        except Exception:
            logger.warning("Activity fetch failed for %s", address)
            return []

    async def get_leaderboard(self, limit: int = 200) -> List[Dict]:
        """Fetch the Polymarket leaderboard — good starting pool of wallets."""
        try:
            data = await self._get(
                f"{POLYMARKET_GRAPHQL_ENDPOINT}/leaderboard",
                params={"limit": limit},
            )
            return data if isinstance(data, list) else []
        except Exception:
            logger.warning("Leaderboard fetch failed")
            return []

    # ── Wallet discovery helpers ───────────────────────────────────────────
    async def discover_wallets_from_market(self, condition_id: str) -> List[str]:
        """Extract unique trader addresses from recent market trades."""
        trades = await self.get_trades_for_market(condition_id, limit=500)
        addresses = set()
        for t in trades:
            for key in ("maker_address", "taker_address", "user", "owner"):
                addr = t.get(key)
                if addr:
                    addresses.add(addr.lower())
        return list(addresses)

    async def discover_wallets_from_markets(
        self, condition_ids: List[str], max_concurrent: int = 5
    ) -> List[str]:
        """Discover wallets across multiple markets concurrently."""
        sem = asyncio.Semaphore(max_concurrent)
        all_addrs: set[str] = set()

        async def _fetch(cid: str):
            async with sem:
                addrs = await self.discover_wallets_from_market(cid)
                all_addrs.update(addrs)

        await asyncio.gather(*[_fetch(cid) for cid in condition_ids])
        return list(all_addrs)


# ── Convenience singleton ─────────────────────────────────────────────────────
_client: Optional[PolymarketClient] = None


async def get_client() -> PolymarketClient:
    global _client
    if _client is None:
        _client = PolymarketClient()
    return _client
