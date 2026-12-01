# Polymarket Paper Market Maker

The simulator replays Polymarket order books and trades to see how quoting decisions affect paper fills and inventory. The baseline quotes around the midpoint. The other strategy uses order book depth and current inventory to adjust its quotes. Both run on the same events so their results can be compared directly.

## Run the example

Use Python 3.12 or later. From the project directory, open PowerShell and run:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev]"
polymm paper
polymm replay --session examples/synthetic-session.jsonl --strategy baseline --fee-bps 10 --output artifacts/replay
polymm report --run artifacts/replay
```

The example uses fictional data. Replay writes metrics and a report under the output directory. The report includes fills, fees, ending inventory, paper return, drawdown, and price movement after fills.

## How fills work

A trade must reach the quoted price and consume the estimated volume ahead of the paper order before it can fill. The simulator limits bids to available cash and sells only tokens it holds. It cancels resting orders when either side of the book is empty and resumes quoting when both sides return.

Replay reads one token per JSONL file and points to the offending line when it encounters invalid input. The public `discover` and `collect` commands use no wallet. Recordings collected from the public feed need a verified aggressor side on trade events before replay can use them.

## Compare strategies

```powershell
polymm compare --output artifacts/study --seed 20261118 --sessions 44 --steps 250
python -m pytest
```

The comparison uses generated order flow. Fee rates and queue positions are simulation assumptions. The exchange interface in this project is used for public market data, and every order is simulated locally. [Methodology](docs/METHODOLOGY.md) · [Input format](docs/CONFIGURATION.md) · [Validation](docs/VALIDATION.md)
