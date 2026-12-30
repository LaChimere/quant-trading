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
├── instruction_broker/  # reads and direct orders for paper instructions
├── strategy/    # signals and target positions
├── orders/      # order formula and pre-trade checks, states, recovery, fill merge
├── ledger/      # the SQLite ledger and its comparison with IB's records
├── run/         # the run and settle commands, the run lock and the schedule
├── submit/      # how approved orders reach IB: the submitter port and the Nautilus node
└── instructions/  # instruction files for the paper account, with a ledger of their own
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
    --day YYYY-MM-DD --kind "opening position" --evidence "<where you saw it>" \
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
afterwards, and it asks before it writes. Use `--day` for the event's actual
exchange session. On trading days it defaults to today's Eastern date.
On weekends and holidays the date is required. The event note retains the
session and the audit timestamp retains the time of entry.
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
explain; the run's report says what to do. A change of the strategy, the instruments, the
limits, the timing, the `[data]` values or `flex.period_days` ends what is unfinished until
the next weekly check, also when it is taken back; the cap, the version, the paths, the
connection, the reports and the Activity query may change. Look for `needs the owner` in the log and in the reports: buys failed on three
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

**When IB Gateway is not logged in.** Its port is then closed. Before each attempt the
tick looks at the port. While it refuses the connection or does not answer, the job waits:
no attempt is used, the account's lock is not taken, and every tick looks again. After a
login the job starts with the next tick, at most five minutes later, with all its
attempts, and counts as on time.

**Log in before the time in the third column.** The last column is not a time to log in
by: the next tick may come too late for it.

| Job | Starts | Log in before | Has to be done before |
|---|---|---|---|
| `settle` | 09:41 ET on a session | 15:50 ET, or 12:50 on a day with an early close | the close |
| `run` | 16:12 ET, or 13:12 after an early close | 09:17 ET on the day of the next open | its cutoff, 09:28 ET with `cutoff_lead_seconds = 120` |
| the last retry for a late dividend | 08:00 ET on the day of the next open | 09:17 ET | the same cutoff |

The time to log in by leaves one tick of five minutes, five minutes for the job and the
send margin. An earlier login also leaves room for a retry, which comes 30 minutes after
a failure.

The log says once that a job waits, when the port is open again, and what was missed.
`status` shows a wait that is under way. `paper-readiness` shows how many waits there
were, how long they took in all and which was the longest. A wait changes no check; a
missed job is a failed one for check 3. When the ledger cannot take the miss at once, the
report says that it is not in the ledger yet, and later ticks write it. The waits are in
`<ledger>.<account>.waits.json` beside the ledger. Move that file along with the ledger.

Only a closed port waits. When the Gateway is logged in but has lost its connection to
IB, when its port answers and the API does not, or when it manages another account, the
attempt fails and counts: three attempts, 30 minutes apart, and then nothing more for
that job. Write `gateway.host` as an IPv4 address, such as `127.0.0.1`. A name can stand
for several addresses; when all of them refuse, the connection does not say so clearly
enough to be taken for a closed port, and an attempt can be used up.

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
account, as for any run (below). The agent runs whatever code is checked out in the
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
The ticks record what they started in `<ledger>.<account>.scheduled.json` beside the
ledger. Earlier versions kept `<account>.scheduled.json` in the locks folder; the next
tick moves it. Move the file along when you move the ledger. If a tick says that it is
missing or cannot be read, look at the log and at IB for open orders first. Then
restore the file, or write `{}` into it to start afresh.

#### Keeping IB Gateway logged in

Only the owner logs in. Three things make the Gateway ask for it:

- **Its daily restart.** The Gateway restarts once a day at the time set under
  Configure → Settings → Lock and Exit, and logs in again with credentials it kept. IB
  can refuse them; the Gateway then stops at the login window with its port closed. In
  six restarts seen in December 2026 that happened four times, for reasons not known.
  Put the restart outside the times of the table above. In that trial it was 22:45 ET.
- **The week.** IB lets the credentials expire [every Sunday at 01:00
  ET](https://www.ibkrguides.com/traderworkstation/auto-restart-considerations.htm).
  The first login after that must be by hand. Do it before Monday 09:17 ET, in time for
  Friday's `run` if it still waits.
- **The same user name elsewhere.** After a login to IB's website with the user name of
  the running Gateway, the Gateway cannot reconnect by itself. Create the Flex queries
  below first and log in to the Gateway afterwards.

A closed port sends no message. Look at `status`, or have something else watch the port.

### Paper instructions

![One command per paper order](docs/images/paper-instructions.svg)

Use [the six operator commands](#send-one-paper-order) for the paper Gateway.
To check a folder of instructions offline, run the separate dry run. It
applies the times and limits and keeps a simulation ledger.

```sh
uv run --locked python -m quant_trading instructions --config <file> --dry-run
```

Both interfaces read the same TOML file. Only `base_contracts` is optional
and defaults to an empty list. Use the exact mode and port shown. Relative
paths start at the file's folder. All example values are invented.

```toml
mode = "paper"
base_contracts = []  # contract ids excluded from existing exposure

[account]
id = "DU0000000"

[gateway]
port = 4002

[paths]
instructions = "instructions"          # the folder with the instruction files
ledger = "ledger/instructions.sqlite"  # a dry run uses instructions.dry-run.sqlite
locks = "locks"                        # the same folder as paths.locks of the rule

[limits]
per_order = "1000"  # US dollars at the reference price
total = "2500"      # all unfinished instructions together
positions = 3       # how many may be unfinished
```

One file holds one instruction and is named after its `id`. Write it under a name that does
not end in `.json`, rename it when it is whole, and do not change it afterwards:

```json
{
  "schema": 1,
  "id": "a1",
  "symbol": "FAKECO",
  "primary_exchange": "NYSE",
  "currency": "USD",
  "shares": 10,
  "reference_price": "50.00",
  "reference_day": "2026-03-02",
  "max_notional": "900",
  "open": {
    "side": "buy",
    "session": "2026-03-03",
    "auction": "open",
    "not_before": "2026-03-03T09:00:00-05:00",
    "send_by": "2026-03-03T09:20:00-05:00"
  },
  "close": {
    "side": "sell",
    "session": "2026-03-05",
    "auction": "close",
    "send_by": "2026-03-05T15:30:00-05:00"
  }
}
```

`side` is `buy` or `sell`, and the closing order is on the other side. `auction` is `open`
or `close`. `id` has 2 to 32 lowercase letters, digits and hyphens, begins and ends with a letter or
digit, and does not begin with `qt-`, which the rule's orders use. Both `send_by` times
must be on their session's day, at 09:26 Eastern or earlier for the opening auction and
at 15:40 or earlier for the closing one (12:40 on an early close). The closing order's
`send_by` must also be after the opening auction.

Each dry-run line says what happened to one instruction: `recorded`, `would send`, `skipped`,
`expired`, `finished`, `refused` or `changed`. The command says each once, except `refused`
and `changed`, which it repeats with status 1 for as long as the file is there. The last line
gives the number of orders this pass would send, of instructions still waiting, of positions
that have not ended, and of files refused or changed.

Removing a file affects future dry runs only. Use `cancel` for a working order.

Keep the configuration file, the instructions, the ledger and the locks outside every git
working copy. Both interfaces refuse paths inside one, even when ignored. The dry run stops
when its clock is behind a moment the ledger has seen, and when the ledger file is empty:
restore that from a backup, since a new one would not know what was already decided.

#### Send one paper order

Use one permanent `paths.locks` folder and one configuration for the account.
Reserve client 71 on `127.0.0.1:4002`. Keep other trading programs off the
same stock. The owner logs in to the paper Gateway. Each command checks
the single managed account and its type on one connection, then exits.

```text
uv run --locked python -m quant_trading.instructions --config FILE status [SYMBOL:EXCHANGE ...]
uv run --locked python -m quant_trading.instructions --config FILE open PATH
uv run --locked python -m quant_trading.instructions --config FILE close PATH
uv run --locked python -m quant_trading.instructions --config FILE reduce SYMBOL:EXCHANGE buy|sell SHARES day|close "REASON" [ID]
uv run --locked python -m quant_trading.instructions --config FILE cancel REF
uv run --locked python -m quant_trading.instructions --config FILE record PATH
```

Use the full path to the unchanged `<id>.json` in `paths.instructions`, or
a path relative to the current directory. Use uppercase listings such as
`FAKECO:NYSE`. Use `AMEX`, `ARCA`, `NASDAQ` or `NYSE` for the primary exchange.
An order needs a unique USD common stock. Subsequent checks use its contract id.
All times below are Eastern. Clock checks allow three seconds of skew.

| Command | Operator action |
| --- | --- |
| `status` | Check positions, all clients' working orders, today's completed orders, executions and commissions. Add listings for quotes, halt status and borrow data. |
| `open` | Check borrow availability and short-sale restrictions separately. Submit once from `not_before` up to but excluding `send_by`. The contract must be flat, free of orders and outside `base_contracts`. |
| `close` | Use the original file on the closing day before `send_by`. First cancel any outstanding opening quantity and confirm cancellation. An exact signed position and consistent cumulative fills are required. A partial fill needs a terminal report. |
| `reduce` | Inspect `status` first. Give a positive whole quantity up to the position, the opposite side, a nonblank reason without control characters and optionally an instruction id to link the fills. Use `day` during regular hours until 30 seconds before the close, or `close` from the open until 20 minutes before the close. Both cutoffs are exclusive, including early closes. |
| `cancel` | Use the exact `ref` from a submission. Only one matching working order with a recorded permanent id can be cancelled. Check again on a fresh connection. |
| `record` | **Run promptly on each fill day.** IB returns executions since midnight. The time zone needs verification. Include an instruction id on `reduce` to record its fills and fees here. For unlinked reductions save the day's `status` output. Repeat for late commissions. A later-day close requires the opening day's saved quantity. A recorded conflict blocks `close`. |

**Send a same-day `close` before midnight on the Gateway computer's clock.** On
2026-12-29 the paper Gateway no longer listed that day's earlier executions and
completed orders after its computer's local midnight. This was seen once, and the
cause is not confirmed. On a computer set to UTC+8, midnight is 11:00 Eastern, or
12:00 during daylight saving time. A `close` on the day of the opening fill needs
that fill from IB in the same call. A saved `record` is checked for conflicts but
does not replace it. After midnight each `close` therefore stops with
`unconfirmed opening fill`, and only `reduce` can close the position that day. A
`close` on a later day uses the saved `record` and is not affected.

Opening and closing auctions use `MKT/OPG` and `MOC/DAY`, respectively.
An intraday reduction uses `MKT/DAY`. All placements require a clear book
on the contract. A change received after a list ends invalidates the read.
`open`, `close`, `reduce` and `cancel` read the working orders before and after the
positions and stop with `snapshot changed` if the two reads do not agree. Run the
command again. This check is for the paper account only (design section 4.11).
**A cancel request can still go to an order that filled or ended while the command
was reading.** IB is expected to refuse it. After every `cancel`, whatever its
result, run `status` on a new connection, and `record` if there were fills.
The account can still change between the final check and broker processing.
Malformed messages discarded by the library and concurrent trading are
outside these checks. No scheduler, monitor, heartbeat, alert or automatic
recovery follows the command. The operator handles any remaining position.

Only `open` applies the limits. The proposed shares at the reference price
must fit both `max_notional` and `limits.per_order`. Count one new order,
each existing non-base position and each non-base pending opening order.
Value positions at absolute shares times IB's average USD stock cost.
Reserve the full original quantity of each pending opening at its recorded
reference price, even after a partial fill. Unidentified orders or unknown
costs outside the base list block entry. Equality with `positions` or
`total` passes.

#### Read the result and journal

Each operator command prints one JSON object. Inspect `result` even on exit 0.
The last status supersedes an earlier acknowledgement. An explicit rejection
takes priority. If the session fails after dispatch, the result is unknown.

| Exit | Result |
| --- | --- |
| 0 | `status` or `record` completed, or IB reported `accepted`, `held`, `rejected`, `inactive`, `filled`, `requested` (cancel pending) or `cancelled` (broker confirmed). A fill can beat a cancel. |
| 1 | `not_sent` with `reason`. If `leg_consumed` is true, the synced attempt already prevents resubmission. Also used for partial `status` or `record`. Check `incomplete`, `missing_fees`, `conflict` and `confirmed`. |
| 2 | `usage` with `reason`. Supply arguments once in the order shown. |
| 3 | `unknown`. A call may have reached IB. `reason` may be missing. |

`session_fault` is optional, with exit 1 or 3. It names the first event the
program saw that made the session invalid, for example that the configured
account is not in this session. A lost connection can also end a command
without it. Then use `reason` if there is one.

On `unknown`, an interrupted command or a missing reply, **do not resubmit**.
Compare the journal with a fresh `status` and the broker's order and execution
views. If IB replied only with an error, check `events[].code` first.
Codes such as 387, 203 or 10052 can leave the result `unknown`. Match
permanent id, reference, client and order ids, contract, side, quantity
and position. A missing row cannot confirm cancellation. Record
fills today. Resolve outstanding orders before considering a reduction.

If the reply lacked a permanent id, run `record PATH` that day. It checks
all clients' working orders. One exact match on reference, client, order id,
contract, side and quantity can supply the missing id. Look for
`perm_source: working` and a positive `perm_id` even on exit 1. Then run
`cancel REF` to request cancellation after a fresh check. If the order
cannot be matched, the account owner must handle it in the IBKR interface.

- `status` gives `clock_seconds` (Gateway minus local), `positions` keyed by
  contract id, `orders`, `completed`, `executions`, `stocks` and `incomplete`.
  A failed list is null. An empty list means the read returned no rows.
  Each working row adds `held`, `why_held` and `remaining` to a nested `order`.
  Missing fields are null. Each stock shows uniqueness, common-stock status,
  contract id, primary exchange, tick 236 (`shortable`, `shortable_shares`),
  bid, ask, last, close, `halted`, `market_data` and error codes when available.
  `halted` is 0 for trading, 1 or 2 for halted and null for any other value.
  A price is null when IB reports that side as empty.
- `market_data` is `live` or `delayed`. It is null, and so is `halted`, if IB
  named no type, another type or more than one type for the data. A paper
  account without a live subscription gets delayed data, about 15 minutes old.
  A delayed `halted` of 0 does not rule out a halt that began since then.
- A stock is `incomplete` if any of these fields is null or IB sent an error.
  Fields that arrived stay in the output. Two errors are expected with delayed
  data and do not count: the refusal of the live request (354, 10089 or 10186)
  and the notice 10167. If IB also ends the delayed request, the stock is
  incomplete and an unhalted 0 becomes null.
- The commands exclusively lock and append to `paths.locks/paper-orders.jsonl`.
  Preserve it and back it up. `new_journal: true` means this invocation
  created a missing file. The first line binds the account by digest.
  Follow the recovery steps below if the new file was unexpected.
- `prepare` stores the action, Eastern time, reference, client and order ids.
  A placement includes the contract id, side, shares, timing, instruction
  digest, reference price, reason and related id. A cancel includes the
  permanent id. The command syncs this line before calling IB. It consumes
  `pi-<id>-open` or `pi-<id>-close` permanently. Reductions use a fresh
  `reduce-<random>` reference and always require a new operator decision.
- `reply` is also the normal write result. It includes `ref`, `client_id`,
  `order_id`, `perm_id` (zero if unknown), `action`, `result` and `events`
  with status, hold reason, permanent id, cumulative fills, rejection flag
  and error code. The wait lasts up to two seconds.
- `record` returns `legs` and `missing_fees`. Each entry covers an attempted
  leg or linked reduction today. It has `ref`, `day`, `perm_id`, `perm_source`
  (journal, working, history or the reason no id was recovered), `terminal`,
  `progress` (highest interim cumulative quantity), `confirmed` (null if
  uncertain), `conflict`, new `fills` and `fees` keyed by execution id.
  Inactive and intermediate statuses alone cannot confirm a fill. Decimal
  values use strings. Both output and journal redact the configured account
  and text matching `D?U[A-Z]?[0-9]{6,}` regardless of case. Keep these
  patterns out of instruction ids.
- For corrections, use the highest numeric revision after the final period
  of each execution id, including its commission. `record` appends a new
  revision without rewriting earlier lines. Apply the same rule when reading
  multiple lines. [IBKR execution ids](https://interactivebrokers.github.io/tws-api/classIBApi_1_1Execution.html)

#### Recover a paper journal

1. Stop submissions. Preserve the original and the newest intact backup.
   For a torn last line, copy only complete, parseable lines to a separate
   recovery file. Keep the damaged file for reconciliation. Treat the torn
   line as a possible submission.
2. Compare the recovery file with today's working and completed orders,
   executions and positions in IBKR. Check saved command outputs and other
   local evidence for missing attempts, including refusals absent from IB.
3. Restore missing `prepare` entries from verified copies and reconcile later
   replies and fills before using the recovered file. If any attempt cannot
   be reconstructed, keep its instruction out of use and have the owner
   resolve outstanding orders in IBKR. Never switch folders to retry a leg.

#### Check the paper Gateway after login

The following acceptance checks require the paper Gateway. Actual auction
responses, simulated locates, tick availability, the midnight time zone and
timing of terminal reports remain unverified for these commands.

- [ ] Start with `status`. Check the clock, positions, working orders and
      test listings. Resolve missing data before trading.
- [ ] IBKR lists auction orders as unsupported in paper accounts.
      Check the actual response to separate one-share opening and closing
      auction orders on different flat contracts in their windows. Check
      for a cancellation or rejection after the first acknowledgement.
      Stop if the required order type is unavailable.
      [IBKR paper account limitations](https://www.interactivebrokers.com/support/faq/content/limitations-paper-trading-account-35807733)
- [ ] Request cancellation of the working test orders. Verify terminal
      reports, fills and positions with `status`. Run `record` that day.
- [ ] Try one complete paper short sale and cover. Check the opening fill
      and signed position before `close`. Record each fill day and verify
      the final flat position, fees and absence of working orders.
- [ ] With a known execution, compare `status` immediately before and after
      local midnight. Record both instants in Eastern time, the Gateway
      time zone and which execution ids remain visible.

### Paper performance

#### One-time Activity Flex setup

1. Do this before logging in to IB Gateway, or log in to it again afterwards ("Keeping IB Gateway logged in"). In IBKR Client Portal, open **Performance & Reports → Flex Queries**. Click **+** under **Activity Flex Query**. Name the query and select just the paper account. Keep the existing Trade Confirmation query for fills.
2. Select the sections and fields below. Save each section. Use USD base currency, XML output, **Last Business Day** and date format `yyyyMMdd`. Include account IDs, zero amounts and audit trail fields. Use `HHmmss` and a semicolon between date and time. The client requests one date at a time.
3. Choose **Continue**, review and **Create**. Copy the new Activity **Query ID** into the existing `[flex]` section of the private `config/paper.toml` as `activity_query_id = "1234567"`, replacing the example digits. The program reuses `QT_FLEX_TOKEN` from the environment or ignored `.env`. `QT_FLEX_QUERY_ID` still identifies the Trade Confirmation query.

| Activity section | Fields |
|---|---|
| Account Information | Account ID, base currency (`currency`) |
| Net Asset Value (NAV) in Base | Report Date, Total, Cash, Stock, Interest Accruals, Dividend Accruals |
| Change in NAV | Starting Value, Ending Value, Asset Transfers (`assetTransfers`), Commissions, Dividends, Withholding Tax, Deposits/Withdrawals, Interest, Change in Dividend Accruals, Change in Interest Accruals |
| Change in Dividend Accruals | Currency, Ex Date, Pay Date, Conid, Quantity, Gross Amount, Tax, Code |
| Cash Transactions, detail | Currency, Conid, Type, Date/Time, Amount, Code. Select only dividends and withholding tax |
| Trades, executions only | Currency, Conid, Level of Detail, IB Execution ID, Order Reference, IB Commission, IB Commission Currency |

Where available, include Action ID, Transaction ID and Original Transaction ID for income. These identify the original debit when a refund arrives later. Keep the paper account's base currency in USD.

IBKR documents [cash transactions](https://www.ibkrguides.com/reportingreference/reportguide/cash%20transactionsfq.htm), [accruals](https://www.ibkrguides.com/reportingreference/reportguide/change%20in%20dividend%20accrualsfq.htm), [trades](https://www.ibkrguides.com/reportingreference/reportguide/financialinformation_fq.htm), [query setup](https://www.ibkrguides.com/brokerportal/performanceandstatements/activityflex.htm), [Change in NAV fields](https://www.ibkrguides.com/reportingreference/reportguide/changeinnav_fq.htm) and [date overrides](https://www.interactivebrokers.com/docs/web-api/flex-web-service/using-flex-web-service/generate-the-report).

#### Deployment checks against real paper statements

Before enabling the daily import, try the query and commands on a private
copy of the ledger. Keep the XML, cash amounts and identifiers private.
Check the following items in order, then repeat on the deployed paper
installation. The field names in the table are the XML attributes.

| Verify | Expected evidence and response to a mismatch |
|---|---|
| **Ex date first** | Inspect both ETFs across an ex date, including the prior session. Compare the statement date with `exDate`. The report counts positive-quantity `Po` postings by ex date once per instrument and warns about a different posting date. `Re` reversals never count. Verify the actual codes and look for postings just outside the export window. |
| NAV row count | One Equity Summary in Base row for the requested report date. Check for an extra prior-day row if the importer rejects the count. |
| Statement generation | `whenGenerated` must be on a later Eastern date. Retry a same-day statement after the next date begins. |
| Ending NAV | `total` and `endingValue` must agree exactly. Compare raw precision on a mismatch. |
| Monday opening | Friday's closing NAV equals Monday's opening NAV, and both accrual balances roll forward. Investigate separate weekend interest entries if continuity fails. |
| Opening cash and accruals | Check `interestAccruals` and `dividendAccruals` and their changes. Opening cash equals opening NAV less opening accruals for a flat launch. Cash, stock and both closing balances must sum to total NAV. |
| Dates and numbers | Use `yyyyMMdd`, `yyyyMMdd;HHmmss` for generation and plain decimal amounts with up to 18 integer and 12 fractional digits, without commas or exponents. |
| Commission signs and currency | Check non-positive USD charges in Trades and Change in NAV, including `ibCommissionCurrency`. Check totals per day. |
| Withholding signs | Verify negative debits and positive refunds. Cash detail must sum to signed daily withholding. Investigate unexpected credits. |
| Refund reference | Check whether IB supplies `originalTransactionID`, `actionID` or the original value date. Inspect any unmatched or ambiguous refund against the original debit. |
| Payments in lieu | Check the transaction type. The importer rejects substitute payments and other unexpected cash types. |
| Fill identifiers | Match IB execution IDs and order references to the API ledger, including both rotation legs and corrections. Compare actual shares at the TRADES close to reported stock value. A gap above 0.05% blocks replay only. Drawdown uses the statement balances. |
| Empty sections | Confirm that Trades, Cash Transactions and Change in Dividend Accruals have empty wrappers on quiet days. Missing sections leave a named gap. Correct the query and reimport to add detail without replacing existing amounts. |
| Fees and transfers | Include `assetTransfers` and reconcile any nonzero value to a confirmed share transfer. Inspect Change in NAV for other fees, internal cash transfers, transaction taxes and other unmodeled changes. The descriptive fields `twr`, `realized` and `changeInUnrealized` are ignored. Reconcile signed gross dividend accruals less tax to the reported change. Request those fields where available. Nonzero unsupported adjustments require investigation before using the returns. |
| Position sizing | Compare the cap for each historical period with the batch's sizing capital, which may be constrained by NAV or available cash plus stock. Import under the effective cap. |
| Daily closes | After settlement check the prior session's final TRADES bars in `snapshots/paper-days`. Verify that the current incomplete bar is absent and both commands show the same cutoff. |

IBKR lists the [NAV components](https://www.ibkrguides.com/reportingreference/reportguide/net%20asset%20value%20%28nav%29%20summary%20in%20base.htm) and [interest accruals](https://ibkrguides.com/reportingreference/reportguide/interest%20accrualsfq.htm).

#### Backfill and checks

After each successful scheduled paper settlement the program records its result,
saves final daily bars separately from the trading snapshots and fetches the latest
missing prior session and one older gap if present. Failures produce a warning
in `scheduled.log`. The next successful settlement tries missing sessions again.
The existing timer handles this. Daily exports require no owner action.

```sh
uv run --locked python -m quant_trading paper-backfill --config config/paper.toml --since YYYY-MM-DD
uv run --locked python -m quant_trading paper-replay --config config/paper.toml
uv run --locked python -m quant_trading paper-readiness --config config/paper.toml
```

Use the launch session for `--since`. Run the initial backfill at deployment.
The first import records the launch. Without a recorded launch the scheduler
uses the account's first batch evaluation. Downloads resume at missing dates.
For offline imports, add `--flex` with one or more XML files or directories of
`*.xml` files, one statement per session. This also works without an Activity
query ID. Keep statements, backups and command output private.

The input XML itself must be outside a Git working copy or ignored there.
Each file may contain up to 2,000 XML elements. A local import may contain
up to 2,000 combined statement and detail rows. Split larger exports into
smaller files and import them in separate runs. The first daily price
snapshot covers available history. Later snapshots append only previously
uncovered dates. A gap in the new tail is retried on the next settlement.

Both read-only commands print the last session with a statement and TRADES bars
for all configured instruments. Later uncovered dates appear in the output.
A lag above three closed exchange sessions leaves all five checks at
"尚无数据" (insufficient evidence). Check 3 reports known job failures through
the current time, even after the cutoff. It includes pending Flex comparisons
for both manual and rule batches. Only jobs completed by the cutoff count
toward the path totals.

The model executes approved rule targets at the intended auction, including
skipped, stopped, denied, cancelled, expired and partially filled orders. A
still-open rule order defers the deviation verdict. Once final, the actual
gap determines the result. Check 4 uses the largest absolute cumulative gap
over the whole period and reports its date. Checks 4 and 5 need 20 sessions,
two fully filled rule orders, continuous history and verified income and fee
details. Check 5 uses actual strategy NAV independently of the model mark.
From Friday's run until Monday's settlement check 4 shows "尚无数据" with
`unsettled rule order` whenever an order waits for the open. That is normal.

In a rotation the buy is on time through the third session after the completed
sale. The model buys on the first of them, so check 4 keeps the cost of every
day lost. Check 3 also wants the run of each evening in between, and reports a
buy after the third session as a late purchase and one that never came as a
missing order. It drops both after four weeks. The model pays the commissions
IB charged; the line `commissions` compares them with the 0.02% of the backtests.
A successful command exit means the report was generated. Read each verdict.

Readiness checks the strategy reserve, then configured SGOV, then the optional
`--treasury SYMBOL`. A rule rotation needs adjacent weekly SPY targets on
opposite sides of zero and two fully executed legs under the same signal,
one to three sessions apart. A retained Treasury position is allowed.
Check 2 shows how often each path came and whether the rule or a manual target
caused it. It needs two buys, two sells, two ex dates of the Treasury ETF and two
rotations by the rule, at least one in each direction. An ex date of SPY, an early
close and a run after late data are not needed. If one came, its scheduled jobs must
have succeeded in time, or the check fails; if none came, the line says
"证据期内未发生" (did not occur in the evidence period). For SPY it says "尚未核对到"
(not checked up to) and a date while the stored prices end before that date and no
shares are held; the check is undecided until the next batch downloads them.
`still needed` lists what is short.

A path that was not handled fails check 2 for good. Find and fix the cause, then
start again with a new ledger file and a flat account.

A rotation appears one session after its purchase, when that day's prices are stored.
Only trading settings reset the four-week observation window, and only the
registered formal ones can pass check 3 (below). A legacy job
with only the old full-file hash can be verified against the identical file.

#### Drill first, then the formal rule

![The two phases of the paper trial](docs/images/paper-phases.svg)

The 210-day rule rotates too rarely to be tested in four weeks. Start with
`window = 2` in `[strategy]` and everything else as in the formal configuration.
The rule then holds SPY after a week whose last close is above the close before it.
With `window = 1` it could never hold. Design section 7.1 has the reasons and the odds.

Register the formal settings when the new ledger exists. Copy the configuration to a
second private file in the same folder, set `window = 210` there, and run:

```sh
uv run --locked python -m quant_trading paper-formal --config config/paper-formal.toml --reason "rule for live trading"
```

Any other average is refused. The first line of `paper-readiness` then says "演练阶段"
(drill phase) or "正式阶段" (formal phase) for the configuration it was started with.
Check 3 cannot pass in the drill. Register again after changing any trading setting,
the cap included.

To switch to the formal rule:

1. Wait until `paper-readiness` shows `rule rotation` with at least one out of SPY and
   one into SPY, or until the sixth weekly check. If a direction is missing then, note
   which; check 2 stays short of it until the 210-day rule rotates that way.
2. Run `status`. Go on only if no order is open and the last rotation has both legs.
   A change during a rotation ends it until the next weekly check.
3. Between two scheduled jobs, set `window = 210` and raise `version` by 1. Change
   nothing else: `id` in `[strategy]` and `paths.ledger` tie the evidence together.
4. Run `status` again, then `paper-readiness`: its first line must say "正式阶段".
   The timer needs no change, since the file's path is the same.
5. After the next weekly check, compare the batch with the 210-day signal. If other
   instruments are held, it sells, and a second batch buys after the next session.

The path counts stay. Check 3 is undecided until four weeks after the last job of the
drill. Checks 1, 4 and 5 go on from the launch.

#### Strategy capital and income

Daily reports show strategy and model NAV, full account NAV, stock value,
strategy cash, idle cash and strategy interest. The two readiness limits use
strategy NAV. The ledger keeps the account totals for comparison. The strategy
starts flat at the lower of opening account NAV and `capital.cap`. Deposits and withdrawals belong to idle cash.
Allocate interest by the opening fraction of cash inside the strategy.
See design section 7.1 for the accrual and return calculations.

The initial backfill records the launch limit. When the cap changes, set
`capital.cap` in the private configuration and record its effective date
before the next import. This command dates the reporting limit. The trading
program uses the configuration directly.

```sh
uv run --locked python -m quant_trading paper-cap --config config/paper.toml --effective YYYY-MM-DD
```

Append changes in date order before importing any affected sessions. A
Saturday change applies from Monday's opening if Monday is a session.
Friday's late statement still uses Friday's limit. The configured schedule
is stored in `paper_limit`. Daily funding is limited by available opening
NAV. Only an effective change transfers capital on the two curves. Neither
gains nor losses reset principal. To reconstruct history, first import the
launch statement at the original cap, register subsequent limits with their
dates, then backfill the outstanding days under the latest configuration.

To correct a mistyped limit date, put the intended amount in the configuration.
Pass the old date to `--replace` and the corrected date to `--effective`.
Both dates and the reason remain in the ledger. The command rechecks
affected historical sizing and rejects a contradiction with a batch.

```sh
uv run --locked python -m quant_trading paper-cap --config config/paper.toml \
    --replace 2072-01-11 --effective 2027-01-11 --reason "Corrected the year"
```

The ledger keeps ex-date accruals and actual cash bookings in `paper_income`,
and execution charges in `paper_commission`. A tax credit without a unique
original withholding stays unresolved. Check the source records when the
daily record check flags a missing link.

#### Confirming an individual paper exception

Use the adjustment ID and the event session, even for a later entry. Check the
quantity and net cash movement against the broker record. Supply the signed
cash impact in USD, including charges, using zero for a noncash change.
The default is zero. Replay applies the confirmed quantity and cash before
that session's orders. The expected cash is the day's change in cash minus
signed execution proceeds, commissions, paid dividends, withholding,
interest and deposits or withdrawals. For several adjustments on the same
day, attribute the residual once and enter zero for the remaining offsetting
items. A mismatch shows the expected remaining amount. Later revisions
cause the program to check the cash again.

An unconfirmed position adjustment blocks drawdown. After confirmation
the return calculation removes the signed market value of transferred shares
plus their cash impact as an end-of-day external flow. It uses the statement
transfer value for an in-kind transfer or the event's closing mark when
the value is absent. The shares remain in the following session's holdings.

```sh
uv run --locked python -m quant_trading paper-confirm --config config/paper.toml \
    --day YYYY-MM-DD --adjustment NUMBER --cash-change=-100.00 --reason "Verified transfer and cash entry"
```

For an IB revision, supply exactly one private, final Activity XML statement
for the selected day, at least as recent as the stored version. First verify
the corrected amounts. The ledger retains both versions and the reason in
the same transaction. Check adjacent opening and closing balances again.

```sh
uv run --locked python -m quant_trading paper-confirm --config config/paper.toml \
    --day YYYY-MM-DD --statement /private/path/revised.xml --reason "IB revised the closing balance"
```

For a refund without the original transaction ID, use the numbered credit
and candidate debits listed by `paper-readiness`. Each number is one-based
within that day's credits or debits, in statement order. Check the amount
and instrument against the original notice. This example links the first
credit on February 16 to the second debit on December 8.

```sh
uv run --locked python -m quant_trading paper-confirm --config config/paper.toml \
    --day 2027-02-16 --refund 1 --withholding 2026-12-08/2 --reason "Checked the SGOV refund notice"
```

Each command accepts one item. Repeated selectors are rejected. Use
`--replace NUMBER` with the active confirmation's number to correct the
day, cash or withholding link for the same item. A later statement
revision automatically supersedes the previous one for that date.
Superseded entries remain visible and only active entries count.

All confirmations require a daily record and a printable single-line reason.
The evidence log lists every confirmation and the checks show
"含人工确认 N 项" where applicable. Conflicting unrelated days, pending
orders and failed checks still require their own resolution.

#### Report correction limits

- A future `whenGenerated` timestamp can be stored. A genuine later export
  with an earlier timestamp then fails the recency check. Verify the export
  and clock before import. If already affected, preserve the current ledger,
  check a private copy from before that import and reconstruct the evidence
  from verified files, retaining all later trading records.
- Revising a past closing NAV can invalidate the next opening NAV. Obtain
  the corrected sequence and confirm each affected day in chronological
  order until all balances roll forward again. A long sequence can require
  one command per session.
- Downgrading to the original schema removes the evidence tables. Reimport
  after upgrading restores statement values but cannot recreate confirmation
  history or its annotations. Keep the full pre-downgrade ledger to compare
  records and re-establish the reviewed links before relying on any verdict.

#### Ledger upgrade and rollback

A paper evidence write, including job recording with the Activity query
enabled, upgrades versions 1–5 to version 6. Before changing tables it reserves the SQLite
writer, flushes a private `<ledger>.v<old-version>-<unique-id>.bak` beside
the ledger and verifies its bytes. Backup failure prevents migration. A
confirmed rollback removes the copy created by that attempt. A process
killed during the transaction may leave a backup. Verify it before use.

Stop the scheduler and all writers. Preserve the current ledger, configuration
and a copy of the original backup separately. Check `PRAGMA integrity_check`
and `PRAGMA user_version` on each candidate. Work on private SQLite backup
copies with owner-only permissions.

1. **Restore the earlier snapshot** when all original tables still match.
   Restore a copy at the configured ledger path along with its original
   build and matching configuration.
2. **Keep newer trading records** when orders, fills, adjustments or other
   state changed. Make a fresh SQLite backup of the stopped version 6
   ledger. On a disposable copy of this latest backup, use the following
   transaction to prepare a version 1 ledger. It removes only the eleven
   evidence tables. Preserve the full version 6 backup for future replay.

```sql
PRAGMA foreign_keys = ON;
BEGIN IMMEDIATE;
DROP TABLE paper_transfer;
DROP TABLE paper_limit_change;
DROP TABLE paper_exception;
DROP TABLE paper_limit;
DROP TABLE paper_validation;
DROP TABLE paper_commission;
DROP TABLE paper_income;
DROP TABLE paper_cap;
DROP TABLE paper_job;
DROP TABLE paper_day;
DROP TABLE paper_launch;
PRAGMA user_version = 1;
COMMIT;
PRAGMA integrity_check;
PRAGMA foreign_key_check;
```

Require `ok` and no foreign-key violations. Compare **every surviving table**
with the preserved current database in both directions, including counts,
order and batch events, executions, adjustments, differences and kill-switch
state. Open the copy with the old build's read-only `status` and verify the
expected account state before replacing the stopped ledger. Use a matching
configuration without `activity_query_id` for a build that predates it.
Restart the scheduler only after verifying `status` again on the restored file.

## Paper tests

These are commands run against the **paper** account (design section 9.1). The owner
logs IB Gateway in; the owner or the agent then runs them, and the steps below are
written for whoever does. pytest and CI never run them against the Gateway.
Before running the read-only commands:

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

To check US common stocks, supply each symbol and primary exchange as a pair.
Replace the fictional listings below with the ones to check.

```bash
uv run --locked python -m tests.paper_tests.instructions XQZX:NYSE YQXZ:NASDAQ
```

The probe requires port 4002. It checks the paper account and records borrow
availability, daily trades and fee history. Keep the JSON file in the ignored
`paper_results/` directory private. Raw error messages can contain account
information. Check the Gateway's volume units before using the figures.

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

Except for the instruction probe, each command prints a few facts as JSON and
writes them to `paper_results/`, which git ignores. These facts hold no account
id, order or amount. A command that cannot go on prints one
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
