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
an order. Put the settings in a git-ignored `.env` at the repository's root:

```text
QT_IB_PORT=4002
QT_IB_CLIENT_ID=17
QT_IB_ACCOUNT=<the paper account id, DU and digits>
```

```bash
uv run --locked python -m tests.paper_tests.connection check
```

```bash
uv run --locked python -m tests.paper_tests.history daily
```

```bash
uv run --locked python -m tests.paper_tests.hours show
```

Each prints a few facts and writes them to `paper_results/`, which git ignores. The
facts hold no account id, order or amount. Tell the agent the outcome in words; do not
share the files, tracebacks or screenshots.

## Fix

Apply safe lint fixes and formatting, then rerun the gate:

```sh
uv run --locked ruff check --fix .
uv run --locked ruff format .
```

The formatter uses single quotes and LF line endings.

## Suppress a diagnostic

Fix the underlying issue first. For an intentional exception, suppress only the
specific diagnostic and explain why it is necessary:

- Ruff: `# noqa: RULE_CODE`
- Pyright: `# pyright: ignore[diagnosticName]`
- ty: `# ty: ignore[rule-name]`

Neither type checker honors `# type: ignore`.

## Tooling

The tool configuration comes from
[python-template-project](https://github.com/LaChimere/python-template-project).
Keep `[dependency-groups].dev` and `[project.optional-dependencies].dev` in
`pyproject.toml` aligned, and refresh `uv.lock` after changing either.

Pyright checks `src` in strict mode, so a third-party package without type
information can fail the gate. Add stubs under `src/stubs` and list that
directory in ty's `environment.extra-paths`, or add a justified suppression that
names the diagnostic.

Pyright does not read `.gitignore`. When a new git-ignored directory can hold
Python files, add it to `exclude` in `pyrightconfig.json`. Text files use LF line
endings on every machine (`.gitattributes`).
