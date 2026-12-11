# Quant Trading

A personal system that computes signals and target positions for US ETFs, turns
them into orders and places them at Interactive Brokers. The design is in
[docs/design.md](docs/design.md). Nothing in this repository is investment advice.

## Setup

Install Python 3.15 and [uv](https://docs.astral.sh/uv/), then run:

```sh
uv sync --locked
uv run --locked pre-commit install
```

## Check

Run the static quality gate. It runs Ruff (lint and format check), Pyright and
ty over the whole project, and fails on errors and warnings:

```sh
uv run --locked pre-commit run --all-files
```

Layout:

```text
src/quant_trading/
├── common/      # checks and bounds shared by the other packages
├── data/        # snapshots of the price series
├── strategy/    # signals and target positions
├── orders/      # order formula and pre-trade checks, states, recovery, fill merge
├── ledger/      # the SQLite ledger and its comparison with IB's records
└── run/         # the run lock and the rebalance schedule
tests/
├── unit_tests/         # one module at a time, mirroring the packages
├── integration_tests/  # several modules together
├── paper_tests/        # commands the owner runs against the paper account
└── repo_tests/         # checks of the repository itself
```

Run the tests:

```sh
uv run --locked pytest
```

GitHub Actions runs the gate and the tests on every pull request
(`.github/workflows/ci.yml`).

## Paper tests

These are commands the owner runs with IB Gateway logged in to the **paper** account
(design section 9.1). pytest and CI never run them, and none of the three below sends
an order. Before running them:

1. In IB Gateway's API settings, turn on **Read-Only API**. That setting, not these
   commands, is what refuses an order.
2. Put the settings in a git-ignored `.env` at the repository's root:

```text
QT_IB_PORT=4002
QT_IB_CLIENT_ID=17
QT_IB_ACCOUNT=<the paper account id, DU and digits>
```

Run them from the repository's root:

```bash
uv run --locked python -m tests.paper_tests.connection check
```

```bash
uv run --locked python -m tests.paper_tests.history daily
```

```bash
uv run --locked python -m tests.paper_tests.hours show
```

Each prints a few facts as JSON and writes them to `paper_results/`, which git ignores.
The facts hold no account id, order or amount. A command that cannot go on prints one
line starting with `stopped:` and nothing else. Tell the agent what was printed in
words, including a `stopped:` line; do not share the files, tracebacks or screenshots.
Run `history daily` again on a later day and once more after SPY's next ex-dividend
date: how the answers change is what matters most.

### The first order test

`moo` sends **one share of SPY** to the paper account as a market-on-open order and
checks whether it survives a disconnect. For `place` and `cancel`, turn the Gateway's
Read-Only API setting **off**; they ask for a yes before anything is sent, showing
the last four characters of the account id.

1. After the close, or on a weekend:

```bash
uv run --locked python -m tests.paper_tests.moo place
```

2. Then, one at a time: disconnect and reconnect; restart the Gateway; log out and in
   again. After each:

```bash
uv run --locked python -m tests.paper_tests.moo check
```

3. To take the order back before the open:

```bash
uv run --locked python -m tests.paper_tests.moo cancel
```

If you let it fill instead, run `check` again after the open. The share then stays in
the paper account; close it by hand when you like. `place` refuses to send a second
order while the first is open or its record is left, and `cancel` clears both.
