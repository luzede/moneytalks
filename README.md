# MoneyTalks — Polymarket Copy Trading Engine

Paper-trade Polymarket by following curated wallet baskets filtered by topic, quality, and consensus signals.

## How it works

```
┌─────────────────────────────────────────────────────────────┐
│  1. BUILD BASKET                                            │
│     Topic keywords → matching markets → discover wallets    │
│     → filter (age, bots, win-rate, alpha) → prune copycats  │
│     → rank → persist basket to disk                         │
├─────────────────────────────────────────────────────────────┤
│  2. SIGNAL ENGINE                                           │
│     Poll basket wallets for new entries every N seconds      │
│     → group by market+side → check 80%+ consensus           │
│     → verify tight price band → check spread not cooked     │
│     → emit signal                                           │
├─────────────────────────────────────────────────────────────┤
│  3. PAPER TRADER                                            │
│     Execute signals with simulated balance ($1,000 default) │
│     → position sizing (max 10% per trade)                   │
│     → slippage simulation → mark-to-market on resolution    │
│     → full PnL tracking & portfolio snapshots               │
└─────────────────────────────────────────────────────────────┘
```

## Setup

```bash
pip install -r requirements.txt
```

## Usage

### 1. Build a wallet basket

```bash
# Default: geopolitics topic, wallets > 6 months old, top 25
python main.py build --topic geopolitics

# Customised
python main.py build --topic crypto --min-age 90 --min-wr 0.60 --max-size 15
```

Available topics: `geopolitics`, `us_politics`, `crypto`, `economics`, `tech`

### 2. List matching markets

```bash
python main.py markets --topic geopolitics
```

### 3. Run a single signal scan

```bash
python main.py scan --topic geopolitics
```

### 4. Run the continuous loop (paper trading)

```bash
python main.py run --topic geopolitics --interval 120
```

This will:
- Poll basket wallets every 2 minutes
- Fire signals when 80%+ consensus is detected
- Execute paper trades automatically
- Print portfolio snapshots every 5 cycles
- Save state on Ctrl+C (resumable)

### 5. Check portfolio status

```bash
python main.py status --topic geopolitics
```

## Wallet Filters

| Filter                   | Default  | Purpose                              |
|--------------------------|----------|--------------------------------------|
| Min wallet age           | 180 days | Only seasoned traders                |
| Max trades/day           | 50       | Bot detection                        |
| Min avg trade size       | $5       | Filter micro-trade bots              |
| Max markets/day          | 30       | Filter spread bots                   |
| Win rate weighting       | 50/30/20 | 7d / 30d / all-time                  |
| Min composite win rate   | 55%      | Floor to enter basket                |
| Min avg alpha            | 5¢       | Must show real edge vs. entry price  |
| Copycat similarity       | 70%      | Prune mirrored wallets               |

## Signal Triggers

A signal fires when **all** of these are true:

1. **Consensus**: ≥80% of basket wallets entered the same outcome
2. **Price band**: All entries within 5¢ of each other
3. **Not cooked**: Current market price still below 85¢ (upside remains)
4. **Not penny-flip**: Price above 10¢ (avoid noise)
5. **Cooldown**: No signal on this market in the last 30 minutes

## Paper Trading

- Starting balance: $1,000
- Max position size: 10% of balance
- Simulated slippage: 50 bps
- Positions close automatically on market resolution
- All trades logged to `data/paper_trades/`
- State is resumable across restarts

## Data Files

```
data/
├── baskets/               # Saved wallet baskets (JSON)
├── paper_trades/          # Trade logs, snapshots, state
├── logs/                  # Application logs
└── config_snapshot.json   # Last-used config
```

## Configuration

All parameters are in `config.py`. You can tweak them directly or override via CLI flags. Config is auto-saved on each run so the engine can resume with the same settings.

## Architecture

| File                | Purpose                                      |
|---------------------|----------------------------------------------|
| `main.py`           | CLI entry point & command dispatch            |
| `config.py`         | All tunable parameters & persistence          |
| `polymarket_api.py` | Async API client (Gamma + CLOB)               |
| `wallet_analyzer.py`| Per-wallet scoring (win rate, alpha, bot det) |
| `basket_builder.py` | End-to-end basket pipeline + copycat pruning  |
| `signal_engine.py`  | Consensus detection & signal emission         |
| `paper_trader.py`   | Simulated execution, PnL, portfolio tracking  |
