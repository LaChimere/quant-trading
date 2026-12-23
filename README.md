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
├── broker/      # what the program reads from IB, through ib_async
├── common/      # checks and bounds shared by the other packages
├── data/        # snapshots of the price series
├── strategy/    # signals and target positions
├── orders/      # order formula and pre-trade checks, states, recovery, fill merge
├── ledger/      # the SQLite ledger and its comparison with IB's records
├── run/         # the run and settle commands, the run lock and the schedule
└── submit/      # how approved orders reach IB: the submitter port and the Nautilus node
tests/
├── unit_tests/         # one module at a time, mirroring the packages
├── integration_tests/  # several modules together
├── e2e_tests/          # whole rebalances as processes against the simulated IB
├── paper_tests/        # commands run against the paper account
├── simulation/         # simulated stand-ins for IB, used by the tests
└── repo_tests/         # checks of the repository itself
```

Run the tests:

```sh
uv run --locked pytest
```

GitHub Actions runs the gate and the tests on every pull request
(`.github/workflows/ci.yml`).

## Run

Start a rebalance with one command and one configuration file per
account (design section 4.7):

```sh
uv run --locked python -m quant_trading status --config config/paper.toml
uv run --locked python -m quant_trading settle --config config/paper.toml
uv run --locked python -m quant_trading run --config config/paper.toml
uv run --locked python -m quant_trading resolve --config config/paper.toml \
    --order <client order id> --state expired --filled 0 --evidence "<where you saw it>"
uv run --locked python -m quant_trading adjust --config config/paper.toml \
    --kind "opening position" --evidence "<where you saw it>" \
    --change <contract id>=+<shares> --closes <difference number>
```

`status` shows what the ledger holds for the account: unfinished orders with their
ids, open differences, the kill switch and who holds the run lock. It changes nothing and
asks IB nothing. Its last line starts with `status: nothing blocks a new batch` or
`status: blocked:`. Its output is for your own screen: do not paste it in a public place. `settle` brings the ledger in line with IB's records and reconciles. `run` does that
first, then prepares a batch, writes its report, asks for the approval and sends.
`resolve` records how an order ended when IB's records cannot settle it and it
blocks the account; it asks before it writes, and what it writes stays.
`adjust` records what the program's orders do not explain, such as a position the
account already held, a trade by hand or a split, and closes the differences it names by
the numbers `status` shows. It records only when the ledger and IB agree on every position
afterwards, and it asks before it writes.
On a configuration whose mode is `live`, `run`, `resolve` and `adjust` are refused with status 2.
`status` and `settle` run there, and so do `kill`, `cancel` and `clear` below, which only cancel.
Settlement requests historical executions when it needs to recover an older
order or check a closed batch. It asks for the previous `flex.period_days`
calendar days through yesterday in US Eastern time, even if the portal
shows Today. A batch waits until the returned report covers its fill date.
Design section 4.10 lists the query settings. Its query id and token go into `QT_FLEX_QUERY_ID`
and `QT_FLEX_TOKEN`, in the environment or a git-ignored `.env`. Without them the
commands run and say that the Flex report was not read.
The configuration file, the ledger, the snapshots and the reports must be
in folders that git ignores, such as `config/` and `reports/`; the run refuses any
that git could commit. The keys of the file are listed in design section 4.7, and
`tests/e2e_tests/scenario.py` holds a complete file with invented values.

To hold a Treasury bill ETF instead of idle cash, list it under `[[instruments]]` and
add this table (design section 4.2). Every value is required; the ones shown are those
to use, with the ETF's IB contract id in place of the 0:

```toml
[strategy.reserve]
contract_id = 0               # the ETF's contract id, as IB gives it
hold_weight = "0.90"          # strategy.contract_id while the signal says hold
hold_reserve_weight = "0.09"  # the ETF while the signal says hold; 1% stays cash
out_reserve_weight = "0.99"   # the ETF while the signal says to be out
band = "0.05"                 # the weekly check leaves smaller differences alone
```

The ETF is first bought at the next weekly check. A batch then sells or buys, never both.
When something is left to do, the next run after a session's close prepares it. The rule
sends nothing while IB lists an order the program did not send, or shares the ledger cannot
explain; the run's report says what to do. A change of any value but `version` and
`capital.cap` ends what is unfinished until the next weekly check, also when it is taken
back. Look for `needs the owner` in the log and in the reports: buys failed on three
sessions, or a rotation was not continued. Without the table the rule holds SPY with the whole capital, or
cash.

**Do not trade by hand in this account while the schedule runs.** The program reads the
positions, then the open orders, then the cash, then the trading hours, and then sends. It
does not see what somebody else does after the last reading of each: a trade after the
positions were read, an order after the open orders were read, a withdrawal after the cash
was read. It can then sell shares that are gone or buy the same twice, and finds out only
at the next settling. Stop the agent first (`launchctl bootout`, below), and run `settle`
and `adjust` before you start it again. This limit is accepted for the paper account and
has to be assessed again before a live one (design section 4.2).

To take the ETF out again, in this order:

1. Stop the scheduled agent, if there is one (`launchctl bootout`, below).
2. Run `settle`, then `status`: no unfinished order and no open difference. Check at IB
   that no order in the ETF is working.
3. After a close, with the table still in place, sell all of it:
   `run --manual-target <the ETF's contract id>=0`. If its data checks fail, the account's
   owner sells it at IB instead; record that with `adjust`.
4. After the fill, run `settle` and `status` again, and check that IB shows no share of it.
5. Remove both the table and the ETF's `[[instruments]]` entry in one edit, raise
   `version`, and start the agent again.

Do not remove only the table: the ETF would still be checked, now with its dividends, and
could stop SPY's rebalance. Do not remove both while some is held: every run would stop.

The kill switch has three commands with the same configuration file (design section
4.4):

```sh
uv run --locked python -m quant_trading kill --config config/paper.toml --reason "why"
uv run --locked python -m quant_trading cancel --config config/paper.toml --order <client order id>
uv run --locked python -m quant_trading clear --config config/paper.toml --reason "why"
```

`kill` sets the account's flag, ends a run that is under way and cancels every order of
the program that IB lists. It needs IB Gateway logged in. Its last line says whether it
is confirmed that no program order is working; when it is not, cancel by hand as the
design's manual fallback says. `cancel` takes back one order without setting the flag.
`clear` clears the flag only when IB lists no program order and the ledger has none
left to settle.

`kill` shows a line as soon as the flag is set and one for each look at IB's list; the
cancels go out at the first look, and the time after that only confirms them. It can
take two acknowledgment timeouts and 20 seconds more.

A known dead end: when `kill` ends a run between two orders, the order that was not
sent stays unsettled. While the order is `submit_unknown`, the account refuses
`clear`. A proven Flex query can establish that the order never filled once its
report covers the session. Otherwise the owner must review the evidence and
use `resolve` if the order can no longer fill (design sections 4.1 and 4.10).

### Scheduled paper runs

On the paper account a timer can start `settle` and `run` (design section 4.7):

```sh
uv run --locked python -m quant_trading scheduled --config config/paper.toml
```

is one tick. It starts `settle` during a session from 09:41 Eastern on a regular day,
and `run` from 12 minutes after an evaluation day's close until its cutoff, each once
a day, and again 30 minutes after a failure, three times at most. With a reserve
instrument `run` starts after every session, in case buys are waiting. If only a missing
Yahoo dividend event blocks both runs before a batch exists, the last retry waits for the
final 90 minutes before the next open and requires confirmation from Yahoo. The same safeguards apply
if the second run starts after a single missing event and cannot record its outcome.
The tick works out the
times from the exchange calendar, so the Mac's time zone does not matter. A scheduled
run approves the rule's batch itself. A tick with nothing to start prints nothing.

Manual targets use interactive `run`. Once the owner logs in to the paper
Gateway, the agent can verify the account, review the report and approve the
batch by entering its id. The owner handles all logins and all live trading.

To install the launchd agent on the Mac, from the repository's root:

```sh
uv run --locked python -m quant_trading scheduled --config config/paper.toml --launchd \
    > ~/Library/LaunchAgents/io.github.lachimere.quant-trading.paper.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/io.github.lachimere.quant-trading.paper.plist
```

The agent's name ends with the configuration file's name, which must not hold the
account id. It starts a tick every five minutes while you are logged in to the Mac,
none while the Mac sleeps, and the next within five minutes of waking: keep the Mac
awake around the open and the close. IB Gateway must be logged in to the paper
account, as for any run. The agent runs whatever code is checked out in the
repository's folder at that moment, so keep that folder on an up-to-date `main`.
A question of the data checks, or a batch you rejected for the same day, stops a
scheduled run for you to run it by hand. The lines of
each start go to `scheduled.log` in the configuration's reports folder. To look and to
stop:

```sh
launchctl print gui/$(id -u)/io.github.lachimere.quant-trading.paper | head -20
tail -50 reports/scheduled.log
launchctl bootout gui/$(id -u)/io.github.lachimere.quant-trading.paper
```

Stop the agent with `launchctl bootout` before an order stage of the paper tests
below, and load it again once `settle` or `adjust` has taken in what the test left:
the tests and the ticks share the paper account. Generate and load the file again
after moving the repository or `uv`. Generate it
from the root of this repository, which it refuses otherwise, and keep the account
id out of the configuration file's path: launchd shows both.
The ticks record what they started in `<account>.scheduled.json` in the locks folder;
delete it only if a tick says it cannot be read.

## Paper tests

These are commands run against the **paper** account (design section 9.1). The owner
logs IB Gateway in; the owner or the agent then runs them, and the steps below are
written for whoever does. pytest and CI never run them, and none of the four below
sends an order. Before running them:

1. In IB Gateway's API settings, turn on **Read-Only API**. That setting, not these
   commands, is what refuses an order.
2. Put the settings in a git-ignored `.env` at the repository's root:

```text
QT_IB_PORT=4002
QT_IB_CLIENT_ID=17
QT_IB_ACCOUNT=<the paper account id: DU, sometimes one capital letter, then digits>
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

```bash
uv run --locked python -m tests.paper_tests.reads all
```

`reads all` runs every read the program itself will use (design section 4.8) and names
the ones that failed in `failed_reads`.

```bash
uv run --locked python -m tests.paper_tests.node start
```

`node start` starts the program's own Nautilus node on the Gateway (design section 4.9),
hands it no order and stops it. `node_started` says whether it connected and loaded SPY
under the expected instrument id; `problem` says why not. `node start_logged` does the
same and keeps Nautilus's log in `paper_results/node_logs/`. That log names the account,
the machine's host name, the process id, order references and venue order ids, and so
can the error lines Nautilus then prints: share neither.

```bash
uv run --locked python -m tests.paper_tests.cancels list
```

`cancels list` reads the open orders the way the kill switch will (design section 4.4)
and counts them. It sends no cancel.

```bash
uv run --locked python -m tests.paper_tests.submit limit
uv run --locked python -m tests.paper_tests.submit cancel
```

`submit limit` is an order stage: it asks first, and the Gateway's Read-Only API
setting must be off. It sends a limit order to buy one share of SPY at 1.00, which
cannot fill, through the program's own Nautilus node, cancels it through the kill
switch's canceller and reports whether the order was acknowledged and is gone.
`submit moo` does the same with a market-on-open order, and is refused on a weekday
from 09:00 to 16:00 Eastern: during the session IB cancels such an order at once. `submit cancel` takes back what either left listed. They
work under their own client id, `QT_IB_SUBMIT_CLIENT_ID` or else `QT_IB_CLIENT_ID`
plus one, which nothing else may use, and touch no order of the other commands.

Each prints a few facts as JSON and writes them to `paper_results/`, which git ignores.
The facts hold no account id, order or amount. A command that cannot go on prints one
line starting with `stopped:` and nothing else. If the owner ran it: tell the agent what
was printed in words, including a `stopped:` line; do not share the files, tracebacks
or screenshots.
Run `history daily` again on a later day and once more after SPY's next ex-dividend
date: how the answers change is what matters most.

### Paper recovery drill

Run from the repository root with `.env` and `config/paper.toml` pointing
to the same paper account and Gateway. The run uses the configuration's
client id and account lock. Start flat, with no working orders, after the
close and before the next opening cutoff. Check the approval report before
typing the batch id. Exit 86 marks the interruption. Any other exit needs
inspection before proceeding.

1. Run `uv run --locked python -m tests.paper_tests.recovery before`.
   This stage cannot send. Its ledger and reports live in `recovery-before/`
   next to the regular ledger. Check for one planned order. Repeat the
   command and expect exit 1 with that order in `submit_unknown`. Check
   that no other batch appeared and IB received no order.
2. With the paper Gateway accepting orders, run
   `uv run --locked python -m tests.paper_tests.recovery after` once.
   This uses the regular paper ledger. Confirm the paper account suffix
   and the single SPY opening buy at the terminal. An acknowledgment
   interrupts the process before it can record the answer.
3. Check the regular ledger for one planned order. Use
   `uv run --locked python -m quant_trading settle --config config/paper.toml`
   to recover it. While it rests, expect one matching order at IB and an
   unfinished order in the ledger. If the command stops unexpectedly,
   keep the reason locally and inspect IB and the ledger before retrying
   settlement. Never repeat the buy to find out whether it went through.
4. After the opening fill, repeat settlement and check `status`. Verify
   one submission, one recorded copy of each execution, a closed batch
   and no reconciliation difference. The paper account now holds SPY.

While the Gateway still lists the completed order and its executions, run
`uv run --locked python -m tests.paper_tests.recovery replay` to check
same-day recovery without sending an order. This requires one closed batch
for today's Eastern session with a single filled order and a clear ledger.
It reads the regular ledger, rebuilds the batch through planning in a
temporary ledger and settles it twice using the API alone. A missing API
record can leave the replay at `submit_unknown` even after the original
batch closed. Keep the original ledger and check the Flex report when
available. A replay does not count as the crash drill.

### The first order test

`moo` sends **one share of SPY** to the paper account as a market-on-open order and
checks whether it survives a disconnect. Turn the Gateway's Read-Only API setting
**off** for `place`, `cancel` and `sell`. Each asks for a yes before anything is sent,
showing the last four characters of the account id, and only at a terminal. The agent
answers through a pseudo-terminal, and only a question that is word for word the
expected one (design section 9.1).

1. After the close, or on a weekend:

```bash
uv run --locked python -m tests.paper_tests.moo place
```

   The order was accepted if `listed_open_after_sending` is true, whatever `status`
   says. Note `status` and `error_code` too.

2. Then, one at a time: disconnect and reconnect; restart the Gateway; log out and in
   again. After each:

```bash
uv run --locked python -m tests.paper_tests.moo check
```

   If `check` stops because the Gateway did not answer, turn Read-Only API off and
   run it again; note that this happened.

3. Either take the order back before the open:

```bash
uv run --locked python -m tests.paper_tests.moo cancel
```

   or let it fill. Then run `check` after the open, on the same day: it records the
   bought share. During trading hours sell it, and run `check` once more:

```bash
uv run --locked python -m tests.paper_tests.moo sell
```

`place` sends nothing while an order of these commands is open or an earlier one is
on record. `sell` only ever sells the one recorded share, once, and only
while the account holds SPY.

Do not trade SPY by hand in the paper account between `place` and the end of the
round trip: the commands cannot tell your shares from theirs.

If something goes wrong:

- A stage crashed or was interrupted: run `check`. It shows what was sent.
- `cancel` reports `still_open_after_cancel` above zero: cancel the order in TWS or
  the Client Portal of the paper account.
- `sell` refuses although the share is there, or `cancel` reports `stage_kept` true
  and `share_recorded` false with nothing open: the commands cannot tell whether
  their share is still in the account, for example because IB no longer lists an
  order while the account holds SPY. Look at the paper account, close the share by
  hand if it is there, then delete `paper_results/moo-stage.json`.
- A stage says the stage file cannot be read: the same, look and then delete it.
