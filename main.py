"""
MoneyTalks — Polymarket Copy Trading Engine

CLI entry point.  Run `python main.py --help` for usage.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from datetime import datetime, timezone

from config import AppConfig

# ── Logging setup ────────────────────────────────────────────────────────────

def _setup_logging(verbose: bool = False):
    level = logging.DEBUG if verbose else logging.INFO
    fmt = "%(asctime)s │ %(levelname)-7s │ %(name)-22s │ %(message)s"
    logging.basicConfig(level=level, format=fmt, datefmt="%H:%M:%S")
    # Quiet noisy libs
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


# ── Commands ─────────────────────────────────────────────────────────────────

async def cmd_build(cfg: AppConfig):
    """Build (or rebuild) the wallet basket for a topic."""
    from basket_builder import build_basket

    print(f"\n  Building basket for topic: {cfg.topic}")
    print(f"  Filters: age≥{cfg.wallet_filter.min_wallet_age_days}d, "
          f"min_wr={cfg.wallet_filter.min_composite_win_rate:.0%}, "
          f"min_alpha={cfg.wallet_filter.min_avg_alpha:.2f}, "
          f"max_size={cfg.wallet_filter.max_basket_size}\n")

    basket, path = await build_basket(cfg)

    print(f"\n  ✓ Basket saved to {path}")
    print(f"  ✓ {len(basket)} wallets in basket\n")

    if basket:
        print(f"  {'#':<4} {'Address':<44} {'WR_7d':>7} {'WR_30d':>7} {'WR_all':>7} {'Comp':>6} {'Alpha':>7} {'PnL':>9}")
        print("  " + "─" * 100)
        for i, p in enumerate(basket, 1):
            print(
                f"  {i:<4} {p.address:<44} "
                f"{p.win_rate_7d:>7.1%} {p.win_rate_30d:>7.1%} {p.win_rate_alltime:>7.1%} "
                f"{p.composite_win_rate:>6.1%} {p.avg_alpha:>7.3f} ${p.total_pnl:>8.2f}"
            )


async def cmd_scan(cfg: AppConfig):
    """Run one signal scan cycle."""
    from basket_builder import load_latest_basket
    from signal_engine import SignalEngine
    from paper_trader import PaperTrader

    basket_data = load_latest_basket(cfg.topic)
    if not basket_data:
        print(f"  ✗ No basket found for topic '{cfg.topic}'. Run `build` first.")
        return

    addresses = [w["address"] for w in basket_data["wallets"]]
    print(f"\n  Scanning {len(addresses)} basket wallets for consensus signals…\n")

    engine = SignalEngine(addresses, cfg.signal)
    signals = await engine.evaluate()

    if not signals:
        print("  No signals triggered this cycle.\n")
        return

    trader = PaperTrader(cfg.paper_trading, topic=cfg.topic)

    for sig in signals:
        print(f"  {sig}")
        pos = trader.execute_signal(sig)
        if pos:
            print(f"    → Paper position opened: {pos.side} {pos.market_slug} @ {pos.entry_price:.3f}\n")

    trader.save_state()
    print(trader.summary_table())


async def cmd_run(cfg: AppConfig):
    """Main loop: continuously scan for signals on a timer."""
    from basket_builder import load_latest_basket
    from signal_engine import SignalEngine
    from paper_trader import PaperTrader

    basket_data = load_latest_basket(cfg.topic)
    if not basket_data:
        print(f"  ✗ No basket found for topic '{cfg.topic}'. Run `build` first.")
        return

    addresses = [w["address"] for w in basket_data["wallets"]]
    engine = SignalEngine(addresses, cfg.signal)
    trader = PaperTrader(cfg.paper_trading, topic=cfg.topic)

    print(f"\n  MoneyTalks engine running")
    print(f"  Topic: {cfg.topic}  |  Basket: {len(addresses)} wallets  |  Interval: {cfg.scan_interval_seconds}s")
    print(f"  Paper balance: ${trader.balance:.2f}")
    print(f"  Press Ctrl+C to stop\n")

    cycle = 0
    try:
        while True:
            cycle += 1
            now = datetime.now(tz=timezone.utc).strftime("%H:%M:%S")
            print(f"  [{now}] Cycle #{cycle}…")

            try:
                # Mark-to-market existing positions
                await trader.mark_to_market()

                # Scan for new signals
                signals = await engine.evaluate()

                for sig in signals:
                    print(f"    {sig}")
                    trader.execute_signal(sig)

                if not signals:
                    print(f"    No new signals")

                trader.save_state()

                # Periodic portfolio print
                if cycle % 5 == 0:
                    print(trader.summary_table())

            except Exception as exc:
                logging.getLogger(__name__).error("Cycle error: %s", exc, exc_info=True)

            await asyncio.sleep(cfg.scan_interval_seconds)

    except KeyboardInterrupt:
        print("\n\n  Shutting down…")
        trader.save_state()
        print(trader.summary_table())
        print("\n  State saved. Goodbye.\n")


async def cmd_status(cfg: AppConfig):
    """Show current paper trading status."""
    from basket_builder import load_latest_basket
    from paper_trader import PaperTrader

    basket_data = load_latest_basket(cfg.topic)
    if not basket_data:
        print(f"  ✗ No basket found for topic '{cfg.topic}'.")
        return

    print(f"\n  Topic: {cfg.topic}")
    print(f"  Basket: {basket_data['wallet_count']} wallets (created {basket_data['created_at']})")
    print(f"  Markets tracked: {basket_data['market_count']}\n")

    trader = PaperTrader(cfg.paper_trading, topic=cfg.topic)
    await trader.mark_to_market()
    print(trader.summary_table())
    trader.save_state()


async def cmd_markets(cfg: AppConfig):
    """List markets matching the topic."""
    from basket_builder import find_topic_markets
    from polymarket_api import get_client

    client = await get_client()
    markets = await find_topic_markets(client, cfg.topic)

    print(f"\n  {len(markets)} markets matching topic '{cfg.topic}':\n")
    for i, m in enumerate(markets[:50], 1):
        question = m.get("question", "?")[:70]
        active = "ACTIVE" if m.get("active") else "CLOSED"
        print(f"  {i:>3}. [{active}] {question}")
    if len(markets) > 50:
        print(f"\n  … and {len(markets) - 50} more")
    await client.close()


# ── CLI Parser ───────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        prog="moneytalks",
        description="Polymarket Copy Trading Engine — paper-trade based on wallet basket consensus",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="Debug logging")

    sub = parser.add_subparsers(dest="command", required=True)

    # build
    p_build = sub.add_parser("build", help="Build a wallet basket for a topic")
    p_build.add_argument("--topic", default="geopolitics", help="Topic slug (default: geopolitics)")
    p_build.add_argument("--min-age", type=int, default=180, help="Min wallet age in days")
    p_build.add_argument("--min-wr", type=float, default=0.55, help="Min composite win rate")
    p_build.add_argument("--max-size", type=int, default=25, help="Max basket size")

    # scan
    p_scan = sub.add_parser("scan", help="Run one signal scan cycle")
    p_scan.add_argument("--topic", default="geopolitics")

    # run
    p_run = sub.add_parser("run", help="Continuous signal loop (paper trading)")
    p_run.add_argument("--topic", default="geopolitics")
    p_run.add_argument("--interval", type=int, default=120, help="Scan interval in seconds")

    # status
    p_status = sub.add_parser("status", help="Show paper trading portfolio status")
    p_status.add_argument("--topic", default="geopolitics")

    # markets
    p_markets = sub.add_parser("markets", help="List markets matching a topic")
    p_markets.add_argument("--topic", default="geopolitics")

    args = parser.parse_args()
    _setup_logging(args.verbose)

    # Build config from CLI args
    cfg = AppConfig.load()
    cfg.topic = getattr(args, "topic", cfg.topic)

    if args.command == "build":
        cfg.wallet_filter.min_wallet_age_days = args.min_age
        cfg.wallet_filter.min_composite_win_rate = args.min_wr
        cfg.wallet_filter.max_basket_size = args.max_size

    if args.command == "run" and hasattr(args, "interval"):
        cfg.scan_interval_seconds = args.interval

    cfg.save()

    # Dispatch
    commands = {
        "build": cmd_build,
        "scan": cmd_scan,
        "run": cmd_run,
        "status": cmd_status,
        "markets": cmd_markets,
    }

    asyncio.run(commands[args.command](cfg))


if __name__ == "__main__":
    main()
