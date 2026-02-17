"""
Paper Trading Engine — simulates trades based on signals without real money.

Tracks:
  - Virtual balance & positions
  - Per-trade PnL (mark-to-market + realised on resolution)
  - Running performance metrics (Sharpe, win rate, avg alpha)
  - Full trade log persisted to disk
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional

from config import PAPER_TRADES_DIR, PaperTradingConfig
from signal_engine import Signal
from polymarket_api import get_client

logger = logging.getLogger(__name__)


# ── Data Structures ──────────────────────────────────────────────────────────

@dataclass
class PaperPosition:
    """An open paper position."""
    market_id: str
    market_slug: str
    side: str
    entry_price: float
    size_usd: float
    shares: float           # size_usd / entry_price
    opened_at: datetime
    signal_consensus: float
    current_price: float = 0.0
    unrealized_pnl: float = 0.0


@dataclass
class PaperTrade:
    """A completed (closed) paper trade."""
    market_id: str
    market_slug: str
    side: str
    entry_price: float
    exit_price: float
    size_usd: float
    shares: float
    pnl: float
    pnl_pct: float
    opened_at: str
    closed_at: str
    close_reason: str       # "resolution" | "manual" | "stop_loss"
    signal_consensus: float


@dataclass
class PortfolioSnapshot:
    """Point-in-time portfolio state."""
    timestamp: str
    balance: float
    open_positions: int
    total_unrealized_pnl: float
    total_realized_pnl: float
    total_trades: int
    win_count: int
    loss_count: int
    win_rate: float
    avg_pnl_per_trade: float


# ── Paper Trading Engine ─────────────────────────────────────────────────────

class PaperTrader:
    """Simulates copy-trade execution on paper."""

    def __init__(self, cfg: PaperTradingConfig, topic: str = "default"):
        self.cfg = cfg
        self.topic = topic
        self.balance = cfg.starting_balance_usd
        self.positions: Dict[str, PaperPosition] = {}   # market_id → position
        self.closed_trades: List[PaperTrade] = []
        self._log_path = PAPER_TRADES_DIR / f"{topic}_trades.jsonl"
        self._snapshot_path = PAPER_TRADES_DIR / f"{topic}_snapshots.jsonl"

        # Load existing state if present
        self._load_state()

    # ── Execute a signal ──────────────────────────────────────────────────

    def execute_signal(self, signal: Signal) -> Optional[PaperPosition]:
        """Open a paper position from a signal.

        Returns the position if opened, None if skipped.
        """
        # Already have a position in this market?
        if signal.market_id in self.positions:
            existing = self.positions[signal.market_id]
            if existing.side == signal.side:
                logger.info("Already positioned %s on %s, skipping", signal.side, signal.market_slug)
                return None
            else:
                # Opposite signal → close existing, then open new
                logger.info("Opposite signal on %s — closing old position first", signal.market_slug)
                self._close_position(signal.market_id, signal.current_price, "signal_reversal")

        # Position sizing: max_position_pct of balance
        max_usd = self.balance * self.cfg.max_position_pct
        if max_usd < 1.0:
            logger.warning("Balance too low ($%.2f) to open position", self.balance)
            return None

        # Apply simulated slippage
        slippage = self.cfg.slippage_bps / 10_000
        entry_price = signal.current_price * (1 + slippage)  # worse fill
        entry_price = min(entry_price, 0.99)

        size_usd = min(max_usd, self.balance)
        shares = size_usd / entry_price

        pos = PaperPosition(
            market_id=signal.market_id,
            market_slug=signal.market_slug,
            side=signal.side,
            entry_price=entry_price,
            size_usd=size_usd,
            shares=shares,
            opened_at=datetime.now(tz=timezone.utc),
            signal_consensus=signal.consensus_pct,
            current_price=entry_price,
        )

        self.balance -= size_usd
        self.positions[signal.market_id] = pos

        logger.info(
            "[PAPER BUY] %s %s @ %.3f | $%.2f (%.1f shares) | balance=$%.2f",
            signal.side, signal.market_slug, entry_price, size_usd, shares, self.balance,
        )

        self._append_log({
            "event": "open",
            "market": signal.market_slug,
            "side": signal.side,
            "price": entry_price,
            "size": size_usd,
            "shares": shares,
            "consensus": signal.consensus_pct,
            "ts": datetime.now(tz=timezone.utc).isoformat(),
        })

        return pos

    # ── Update positions with live prices ─────────────────────────────────

    async def mark_to_market(self):
        """Update unrealized PnL for all open positions."""
        if not self.positions:
            return

        client = await get_client()

        for mid, pos in list(self.positions.items()):
            try:
                market_data = await client.get_market(mid)

                # Check if market resolved
                resolved = market_data.get("resolved", False)
                resolution = market_data.get("resolution")

                if resolved and resolution is not None:
                    resolution = str(resolution).upper()
                    exit_price = 1.0 if resolution == pos.side else 0.0
                    self._close_position(mid, exit_price, "resolution")
                    continue

                # Get live price
                tokens = market_data.get("tokens", market_data.get("clobTokenIds", []))
                if isinstance(tokens, list) and tokens:
                    token_id = None
                    for tok in tokens:
                        if isinstance(tok, dict) and tok.get("outcome", "").upper() == pos.side:
                            token_id = tok.get("token_id")
                            break
                        elif isinstance(tok, str):
                            token_id = tok
                            break
                    if token_id:
                        live = await client.get_price(token_id)
                        pos.current_price = live
                        pos.unrealized_pnl = (live - pos.entry_price) * pos.shares
            except Exception as exc:
                logger.debug("MTM failed for %s: %s", mid, exc)

    def _close_position(self, market_id: str, exit_price: float, reason: str):
        """Close a position and record the trade."""
        pos = self.positions.pop(market_id, None)
        if pos is None:
            return

        pnl = (exit_price - pos.entry_price) * pos.shares
        pnl_pct = (exit_price - pos.entry_price) / pos.entry_price if pos.entry_price > 0 else 0
        proceeds = pos.shares * exit_price
        self.balance += proceeds

        trade = PaperTrade(
            market_id=market_id,
            market_slug=pos.market_slug,
            side=pos.side,
            entry_price=pos.entry_price,
            exit_price=exit_price,
            size_usd=pos.size_usd,
            shares=pos.shares,
            pnl=pnl,
            pnl_pct=pnl_pct,
            opened_at=pos.opened_at.isoformat(),
            closed_at=datetime.now(tz=timezone.utc).isoformat(),
            close_reason=reason,
            signal_consensus=pos.signal_consensus,
        )
        self.closed_trades.append(trade)

        logger.info(
            "[PAPER CLOSE] %s %s @ %.3f → %.3f | PnL=$%.2f (%.1f%%) | reason=%s | balance=$%.2f",
            pos.side, pos.market_slug, pos.entry_price, exit_price,
            pnl, pnl_pct * 100, reason, self.balance,
        )

        self._append_log({
            "event": "close",
            "market": pos.market_slug,
            "side": pos.side,
            "entry": pos.entry_price,
            "exit": exit_price,
            "pnl": round(pnl, 4),
            "reason": reason,
            "ts": datetime.now(tz=timezone.utc).isoformat(),
        })

    # ── Portfolio snapshot ────────────────────────────────────────────────

    def snapshot(self) -> PortfolioSnapshot:
        """Generate a point-in-time portfolio summary."""
        total_unrealized = sum(p.unrealized_pnl for p in self.positions.values())
        wins = [t for t in self.closed_trades if t.pnl > 0]
        losses = [t for t in self.closed_trades if t.pnl <= 0]
        total_realized = sum(t.pnl for t in self.closed_trades)
        n = len(self.closed_trades)

        snap = PortfolioSnapshot(
            timestamp=datetime.now(tz=timezone.utc).isoformat(),
            balance=round(self.balance, 2),
            open_positions=len(self.positions),
            total_unrealized_pnl=round(total_unrealized, 2),
            total_realized_pnl=round(total_realized, 2),
            total_trades=n,
            win_count=len(wins),
            loss_count=len(losses),
            win_rate=len(wins) / n if n > 0 else 0.0,
            avg_pnl_per_trade=total_realized / n if n > 0 else 0.0,
        )

        self._append_snapshot(snap)
        return snap

    def summary_table(self) -> str:
        """Return a human-readable summary of the portfolio."""
        snap = self.snapshot()
        lines = [
            "╔══════════════════════════════════════════════════╗",
            "║          PAPER TRADING PORTFOLIO                 ║",
            "╠══════════════════════════════════════════════════╣",
            f"║  Balance:            ${snap.balance:>10.2f}              ║",
            f"║  Open Positions:     {snap.open_positions:>10}              ║",
            f"║  Unrealized PnL:     ${snap.total_unrealized_pnl:>10.2f}              ║",
            f"║  Realized PnL:       ${snap.total_realized_pnl:>10.2f}              ║",
            f"║  Total Trades:       {snap.total_trades:>10}              ║",
            f"║  Win Rate:           {snap.win_rate:>10.1%}              ║",
            f"║  Avg PnL/Trade:      ${snap.avg_pnl_per_trade:>10.2f}              ║",
            "╚══════════════════════════════════════════════════╝",
        ]

        if self.positions:
            lines.append("\n  Open Positions:")
            lines.append(f"  {'Market':<30} {'Side':<5} {'Entry':>7} {'Now':>7} {'PnL':>8}")
            lines.append("  " + "─" * 60)
            for pos in self.positions.values():
                lines.append(
                    f"  {pos.market_slug[:30]:<30} {pos.side:<5} "
                    f"{pos.entry_price:>7.3f} {pos.current_price:>7.3f} "
                    f"${pos.unrealized_pnl:>7.2f}"
                )

        return "\n".join(lines)

    # ── Persistence ───────────────────────────────────────────────────────

    def _append_log(self, entry: Dict):
        with open(self._log_path, "a") as f:
            f.write(json.dumps(entry) + "\n")

    def _append_snapshot(self, snap: PortfolioSnapshot):
        with open(self._snapshot_path, "a") as f:
            f.write(json.dumps(asdict(snap)) + "\n")

    def save_state(self):
        """Persist full state for resumption."""
        state = {
            "balance": self.balance,
            "positions": {
                k: {
                    "market_id": v.market_id,
                    "market_slug": v.market_slug,
                    "side": v.side,
                    "entry_price": v.entry_price,
                    "size_usd": v.size_usd,
                    "shares": v.shares,
                    "opened_at": v.opened_at.isoformat(),
                    "signal_consensus": v.signal_consensus,
                    "current_price": v.current_price,
                }
                for k, v in self.positions.items()
            },
            "closed_count": len(self.closed_trades),
        }
        state_path = PAPER_TRADES_DIR / f"{self.topic}_state.json"
        state_path.write_text(json.dumps(state, indent=2))

    def _load_state(self):
        """Resume from saved state if it exists."""
        state_path = PAPER_TRADES_DIR / f"{self.topic}_state.json"
        if not state_path.exists():
            return

        try:
            state = json.loads(state_path.read_text())
            self.balance = state.get("balance", self.cfg.starting_balance_usd)

            for k, v in state.get("positions", {}).items():
                self.positions[k] = PaperPosition(
                    market_id=v["market_id"],
                    market_slug=v["market_slug"],
                    side=v["side"],
                    entry_price=v["entry_price"],
                    size_usd=v["size_usd"],
                    shares=v["shares"],
                    opened_at=datetime.fromisoformat(v["opened_at"]),
                    signal_consensus=v["signal_consensus"],
                    current_price=v.get("current_price", v["entry_price"]),
                )

            logger.info("Resumed paper state: balance=$%.2f, %d open positions",
                        self.balance, len(self.positions))
        except Exception as exc:
            logger.warning("Failed to load paper state: %s", exc)
