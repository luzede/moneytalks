"""
Basket Builder — assembles a curated wallet basket for a given topic.

Pipeline:
  1. Find Polymarket markets matching the topic keywords
  2. Discover wallets that traded those markets
  3. Fetch activity for each wallet & run the analyzer
  4. Detect & prune copycat clusters
  5. Rank survivors by composite score and trim to basket size
  6. Persist the basket to disk
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections import defaultdict
from datetime import datetime, timezone
from itertools import combinations
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from config import (
    BASKETS_DIR,
    TOPIC_KEYWORDS,
    AppConfig,
    WalletFilterConfig,
)
from polymarket_api import PolymarketClient, get_client
from wallet_analyzer import WalletProfile, analyze_wallet

logger = logging.getLogger(__name__)


# ── Topic → Market matching ──────────────────────────────────────────────────

def _matches_topic(market: Dict, keywords: List[str]) -> bool:
    """Return True if any keyword appears in the market's question/description."""
    text = " ".join([
        str(market.get("question", "")),
        str(market.get("description", "")),
        str(market.get("slug", "")),
        str(market.get("category", "")),
        " ".join(market.get("tags", []) if isinstance(market.get("tags"), list) else []),
    ]).lower()
    return any(kw in text for kw in keywords)


async def find_topic_markets(client: PolymarketClient, topic: str) -> List[Dict]:
    """Return all markets that match the topic keywords."""
    keywords = TOPIC_KEYWORDS.get(topic, [])
    if not keywords:
        raise ValueError(f"Unknown topic '{topic}'. Available: {list(TOPIC_KEYWORDS)}")

    logger.info("Fetching markets for topic '%s' (%d keywords)…", topic, len(keywords))

    # Fetch both active and recently closed (for historical win-rate data)
    active_markets = await client.get_all_markets(active=True)
    closed_markets = await client.get_all_markets(active=False, closed=True)

    all_markets = active_markets + closed_markets
    matches = [m for m in all_markets if _matches_topic(m, keywords)]
    logger.info("Found %d/%d markets matching topic '%s'", len(matches), len(all_markets), topic)
    return matches


# ── Copycat Cluster Detection ────────────────────────────────────────────────

def _trade_fingerprint(trade: Dict) -> Tuple[str, str]:
    """Return (market_id, side) for a trade."""
    return (trade.market_id, trade.side)


def detect_copycat_clusters(
    profiles: List[WalletProfile],
    similarity_threshold: float = 0.70,
    time_window_sec: int = 60,
) -> List[Set[str]]:
    """Find clusters of wallets that mirror each other's trades.

    Two wallets are "copycats" if >threshold of their trades are on the
    same market+side within time_window_sec of each other.

    Returns list of clusters (sets of addresses).  The basket builder
    should keep only the best wallet from each cluster.
    """
    if len(profiles) < 2:
        return []

    # Build per-wallet trade index: {(market_id, side): [timestamps]}
    wallet_index: Dict[str, Dict[Tuple[str, str], List[float]]] = {}
    for p in profiles:
        idx: Dict[Tuple[str, str], List[float]] = defaultdict(list)
        for t in p.trades:
            idx[(t.market_id, t.side)].append(t.timestamp.timestamp())
        wallet_index[p.address] = idx

    # Compare all pairs
    adjacency: Dict[str, Set[str]] = defaultdict(set)

    for p1, p2 in combinations(profiles, 2):
        idx1 = wallet_index[p1.address]
        idx2 = wallet_index[p2.address]

        common_keys = set(idx1) & set(idx2)
        if not common_keys:
            continue

        # Count time-aligned overlaps
        overlaps = 0
        total = 0
        for key in common_keys:
            ts1_list = sorted(idx1[key])
            ts2_list = sorted(idx2[key])
            total += max(len(ts1_list), len(ts2_list))

            j = 0
            for t1 in ts1_list:
                while j < len(ts2_list) and ts2_list[j] < t1 - time_window_sec:
                    j += 1
                if j < len(ts2_list) and abs(ts2_list[j] - t1) <= time_window_sec:
                    overlaps += 1

        if total > 0 and overlaps / total >= similarity_threshold:
            adjacency[p1.address].add(p2.address)
            adjacency[p2.address].add(p1.address)

    # BFS to find connected components (clusters)
    visited: Set[str] = set()
    clusters: List[Set[str]] = []

    for addr in adjacency:
        if addr in visited:
            continue
        cluster: Set[str] = set()
        queue = [addr]
        while queue:
            node = queue.pop()
            if node in visited:
                continue
            visited.add(node)
            cluster.add(node)
            queue.extend(adjacency[node] - visited)
        if len(cluster) > 1:
            clusters.append(cluster)

    logger.info("Detected %d copycat clusters across %d wallets", len(clusters), len(profiles))
    return clusters


def prune_copycats(
    profiles: List[WalletProfile],
    clusters: List[Set[str]],
) -> List[WalletProfile]:
    """Keep only the best wallet (highest composite score) from each cluster."""
    by_addr = {p.address: p for p in profiles}
    to_remove: Set[str] = set()

    for cluster in clusters:
        ranked = sorted(cluster, key=lambda a: by_addr[a].composite_win_rate, reverse=True)
        # Keep the best, remove the rest
        to_remove.update(ranked[1:])
        logger.info(
            "Cluster of %d copycats — keeping %s (wr=%.2f), removing %d",
            len(cluster), ranked[0], by_addr[ranked[0]].composite_win_rate, len(ranked) - 1,
        )

    return [p for p in profiles if p.address not in to_remove]


# ── Ranking ──────────────────────────────────────────────────────────────────

def rank_profiles(profiles: List[WalletProfile]) -> List[WalletProfile]:
    """Rank by a combined score: composite_win_rate * 0.6 + avg_alpha * 0.4."""
    for p in profiles:
        p._rank_score = p.composite_win_rate * 0.6 + min(p.avg_alpha, 0.5) * 2.0 * 0.4  # type: ignore[attr-defined]
    return sorted(profiles, key=lambda p: p._rank_score, reverse=True)  # type: ignore[attr-defined]


# ── Basket Persistence ───────────────────────────────────────────────────────

@staticmethod
def _serialize_profile(p: WalletProfile) -> Dict:
    return {
        "address": p.address,
        "age_days": p.age_days,
        "total_trades": p.total_trades,
        "topic_trades": p.topic_trades,
        "win_rate_7d": round(p.win_rate_7d, 4),
        "win_rate_30d": round(p.win_rate_30d, 4),
        "win_rate_alltime": round(p.win_rate_alltime, 4),
        "composite_win_rate": round(p.composite_win_rate, 4),
        "avg_alpha": round(p.avg_alpha, 4),
        "total_pnl": round(p.total_pnl, 2),
        "avg_trades_per_day": round(p.avg_trades_per_day, 2),
        "avg_trade_size": round(p.avg_trade_size, 2),
        "is_bot": p.is_bot,
    }


def save_basket(topic: str, profiles: List[WalletProfile], market_ids: List[str]):
    """Persist a basket to JSON."""
    ts = datetime.now(tz=timezone.utc).strftime("%Y%m%d_%H%M%S")
    path = BASKETS_DIR / f"{topic}_{ts}.json"
    data = {
        "topic": topic,
        "created_at": ts,
        "market_count": len(market_ids),
        "market_ids": market_ids[:50],  # store sample
        "wallet_count": len(profiles),
        "wallets": [_serialize_profile(p) for p in profiles],
    }
    path.write_text(json.dumps(data, indent=2))
    logger.info("Basket saved → %s (%d wallets)", path, len(profiles))
    return path


def load_latest_basket(topic: str) -> Optional[Dict]:
    """Load the most recent basket file for a topic."""
    files = sorted(BASKETS_DIR.glob(f"{topic}_*.json"), reverse=True)
    if not files:
        return None
    return json.loads(files[0].read_text())


# ── Main Pipeline ────────────────────────────────────────────────────────────

async def build_basket(cfg: AppConfig) -> Tuple[List[WalletProfile], Path]:
    """End-to-end basket construction pipeline.

    Returns (profiles_in_basket, basket_file_path).
    """
    client = await get_client()
    wf = cfg.wallet_filter
    topic = cfg.topic

    # 1. Find topic markets
    markets = await find_topic_markets(client, topic)
    market_ids = [str(m.get("conditionId") or m.get("condition_id") or "") for m in markets]
    topic_market_set = set(market_ids)

    if not market_ids:
        raise RuntimeError(f"No markets found for topic '{topic}'")

    # 2. Discover wallets (from leaderboard + market trades)
    logger.info("Discovering wallets …")
    leaderboard = await client.get_leaderboard(limit=200)
    lb_addrs = [str(e.get("address") or e.get("user") or "").lower() for e in leaderboard if e.get("address") or e.get("user")]

    # Also crawl the most active topic markets for extra wallet discovery
    sample_market_ids = market_ids[:20]  # cap to avoid rate-limit storms
    market_addrs = await client.discover_wallets_from_markets(sample_market_ids)

    all_addresses = list(set(lb_addrs + market_addrs))
    logger.info("Discovered %d unique wallet addresses", len(all_addresses))

    # 3. Analyse each wallet
    logger.info("Analysing %d wallets (this may take a while) …", len(all_addresses))
    sem = asyncio.Semaphore(10)
    profiles: List[WalletProfile] = []

    async def _analyze(addr: str):
        async with sem:
            activity = await client.get_wallet_activity(addr, limit=500)
            profile = analyze_wallet(addr, activity, wf, topic_market_set)
            return profile

    results = await asyncio.gather(*[_analyze(a) for a in all_addresses], return_exceptions=True)
    for r in results:
        if isinstance(r, WalletProfile):
            profiles.append(r)
        elif isinstance(r, Exception):
            logger.debug("Wallet analysis error: %s", r)

    # 4. Filter
    passed = [p for p in profiles if p.passes_filters]
    logger.info(
        "Filter pass: %d / %d wallets survived",
        len(passed), len(profiles),
    )

    if len(passed) < wf.min_basket_size:
        logger.warning(
            "Only %d wallets passed (min %d). Relaxing composite win-rate by 10%%…",
            len(passed), wf.min_basket_size,
        )
        relaxed_threshold = wf.min_composite_win_rate * 0.9
        passed = [
            p for p in profiles
            if not p.is_bot
            and p.age_days >= wf.min_wallet_age_days
            and p.total_trades >= wf.min_total_trades
            and p.composite_win_rate >= relaxed_threshold
        ]

    # 5. Copycat detection
    clusters = detect_copycat_clusters(passed, wf.copycat_similarity_threshold, wf.copycat_time_window_sec)
    pruned = prune_copycats(passed, clusters)

    # 6. Rank & trim
    ranked = rank_profiles(pruned)
    basket = ranked[: wf.max_basket_size]

    logger.info(
        "Final basket: %d wallets (top composite WR: %.2f, top alpha: %.3f)",
        len(basket),
        basket[0].composite_win_rate if basket else 0,
        basket[0].avg_alpha if basket else 0,
    )

    # 7. Save
    path = save_basket(topic, basket, market_ids)
    return basket, path
