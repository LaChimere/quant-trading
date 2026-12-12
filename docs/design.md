# Personal quant signal system: MVP design

> Status: agreed with the owner and reviewed on 2026-12-08 and 2026-12-09. The owner decided the review questions O1 to O7 on 2026-12-08 (section 8.2). Implementation has started with the run lock of section 4, the order and batch state model, the recovery table, the fill merge, the ledger file and the reconciliation comparisons of section 4.1, the order formula and pre-trade checks of sections 3 and 4.2, the target function of section 4.2, and the snapshot store, the data checks, the rebalance schedule and the moving-average signal (section 4.6, D14), and the reads from IB with their simulated stand-in (section 4.8); no run uses them yet, and only the paper commands of section 9.1 connect to IB. Each of these sections lists the readings that the owner has not yet confirmed.
> Facts about frameworks, brokers and products are as of the access dates given. This is not investment advice, and tax is out of scope.

## How to read this document

- Evidence levels:
  - **a**: our own experiment, run from the research prototypes or the review's scripts.
  - **b**: a primary source, such as official docs, source code pinned to a commit, or an exchange or regulator publication.
  - **c**: a secondary source or an inference.
- IBKR is the company and its apps. IB means its trading systems and API.
- D1 to D17 are design decisions (section 5). O1 to O7 are the review questions (section 8.2).
- "Research note N" and paths under `research/prototypes/` refer to the research notes, experiment scripts and results that preceded this design. They are kept in the owner's research archive, not in this repository.

## 1. Goals and scope

| Item | Scope |
|---|---|
| What | A personal system that computes signals and target positions for US ETFs, turns them into orders and places them at Interactive Brokers (IBKR). Pre-tax |
| Instruments | US ETFs, not leveraged or inverse. Options come after the MVP, standalone or on top of ETF holdings; the first option phase is covered calls, cash-secured puts, protective puts and collars |
| Frequency | Daily, weekly or monthly, chosen per strategy. No intraday or high-frequency trading |
| Objectives | Excess return, risk-adjusted return and drawdown control, compared side by side; none chosen in advance |
| Benchmarks | SPY and QQQ buy-and-hold with dividends reinvested, two separate lines for every strategy |
| Broker | IBKR first; Schwab may come later |
| MVP | ETFs only, one plumbing strategy, on the IBKR paper account and then the live account (D1, D15) |
| Owner's location | Varies; the owner may be in any time zone. All times here are US Eastern (ET), and no step may need the owner at a fixed ET time (O1) |

## 2. Constraints

- **Out-of-sample lock.** Research reads only data dated 2020-12-31 or earlier (owner, 2026-11-29; dates in `research/prototypes/periods.json`). Raw data is downloaded in full. The lock covers research and strategy selection, not the operating pipeline (O5):
  - Research code reads prices only through one loader that cuts the data off at the lock date, with a test of the cutoff. Reading later rows needs the owner's approval and an explicit loader argument. The loader is built before strategy research; the MVP does not use it.
  - The operating pipeline reads current prices without asking, because it does not choose or tune strategies.
  - Paper and live results are not evidence for choosing or tuning a strategy, and batch reports show no performance statistics over the locked period.
- **Keep research light.** No heavy installs and no data purchases without the owner's agreement.
- **Accounts and keys.** The owner registers all accounts. Keys reach the code only through environment variables or a git-ignored `.env`. Before an experiment that needs an account, key or paid trial, list what it needs and what it costs. The assistant does not log in to the brokerage and does nothing on the live account; the owner runs anything that touches it. On the paper account, once the owner has logged in, the assistant runs the tests of section 9 itself, order stages included (owner, 2026-12-12).
- **Schwab.** No automated access to Schwab websites (owner's rule). Schwab's developer portal terms also forbid it.
- **No self-built trading engine.** Use an existing framework with at least 10,000 GitHub stars.

## 3. Architecture

![Architecture: our code computes targets, orders and the ledger and reads IB's records through ib_async; a NautilusTrader node submits orders through IB Gateway](images/architecture.svg)

- Orders = target positions − (current positions + open orders). IB is the record. Positions and open orders are read from IB, and the ledger is checked against IB.
- Each batch is bound to one IB account id, and a run stops if the connected account differs. Every read from IB is filtered by that account id. A login with several accounts returns all of them (ib_async `positions()` without an account; b).
- We set each order's `client_order_id` to the batch id plus a sequence number, in ASCII and without `:`. Nautilus writes it into IB's `orderRef` and drops text after the last `:` when reading back ([R4]).
- Backtests call the same target and order functions as live trading. Only the order type differs, because Nautilus backtests reject auction orders (D7).

## 4. One rebalance

![One rebalance: steps a to g in one run, then step h in a later run after the fill session](images/rebalance.svg)

![Weekly timeline in ET: the submit window, resting orders, the opening auction and the later settlement run](images/timeline.svg)

- **Timing (O1).** Steps a to g are one run, started any time between the evaluation day's close and the fill session's submit cutoff. Step h is any later run. The run does not stay connected until the fill. As the timeline shows, the wait would cross IB Gateway's daily restart and, over a weekend, the Sunday token expiry that needs a manual login (research note 18).
- **Condition and fallback (D5).** Paper tests must show that orders survive the disconnect, the daily restart and a Gateway logout, and that a later run can read their fills (section 9). If not, the run sends a plain day order during the regular session and stays connected until it is final. This fallback needs the owner at the computer between 09:30 and 16:00 ET, which relaxes the rule in section 1. Its fill price then differs from the auction price the backtests assume, by an amount not yet measured.
- **One run per account at a time.** A run holds the account's run lock, an operating-system file lock, from start to exit, and writes its process id into the lock file. The operating system releases the lock when the process ends, even after a crash. Without it, two runs started minutes apart can both send the same order (a, state model, 2026-12-08).

  Where the text above is silent, the code does the following. The owner has not confirmed these readings:
  1. **Lock file.** One file per account, `<account>.lock`, in a folder given by configuration; the account id must be 1 to 32 letters and digits. The file is created when missing, readable by its owner only, and never deleted. A symbolic link in its place is refused.
  2. **Kind of lock.** A POSIX record lock (`fcntl`), on macOS and Linux only. A forked child does not inherit it. The process loses it by closing any descriptor of the lock file. The module makes Python refuse to open a held lock file by its path in the holder's process, which stops the likely accidents and not every way. The run can ask the kernel, through a second process, whether it still holds the lock; when the run does so belongs to the run. A BSD `flock` was tried first and dropped: a forked child keeps it held, it cannot name its holder, and a probe of it can refuse a starting run (review of the run lock, 2026-12-11).
  3. **The holder's id.** The module reports the id the kernel gives for the lock's holder. Section 4.4 says the tool signals "the process id in the lock file"; the file's id is the last writer's and can be stale, so the module offers the kernel's instead, and which one the tool uses is decided with the kill switch. When the kernel names no holder that can be signalled, the module says the lock is held and gives no id. Between asking and signalling the holder can still end and its id be reused; asking again before each signal narrows that and does not close it.
  4. **Waiting.** A run that finds the lock held stops at once and names the holder's process id. A process cannot take a lock it already holds. The kill-switch tool, the clearing command and the single-order cancel wait for a time they choose, ten minutes at most, trying about every 50 ms; a run started in between can take the lock first.
  5. **Not told apart.** The lock does not record whether its holder is a run or a tool, and a lock file that is deleted while held lets a second process lock a new file of the same name.

### 4.1 Order states and recovery

![Order states: solid arrows are seen by the submitting run, dashed arrows are set by recovery from IB's record](images/order-states.svg)

- **Only IB's order record makes a state final.** The exception is `denied`, which Nautilus sets before the order leaves the process. The IB adapter denies orders only before sending them (`execution/commands.rs` lines 138 to 194; b). Nautilus emits the same `OrderRejected` and `OrderCanceled` events for its own reconciliation and for IB's `Inactive` status, without an IB error code ([R6]). Such an event moves the order to `submit_unknown`, and recovery settles it. Keep Nautilus's default of retaining unresolved orders.
- **Cancel requests are recorded before sending.** This separates `cancelled` from `expired`. A manual cancel in IBKR's apps needs no record; such an order ends `expired`.
- **IB ids.** On acknowledgment the ledger stores the client id and the venue order id that Nautilus reports. It is `PERM-<permId>` when IB has assigned a `permId`, and IB's `orderId` otherwise (`execution/parse.rs` lines 482 to 488; b). Recovery fills in whichever id is missing from the raw lists. Each fill is stored with its execution id.
- **Batches.**
  - A batch is `prepared`, then `approved` or `rejected`, then `sent` once its orders are `planned`. It is `closed` when every order is final (`filled`, `cancelled`, `expired` or `denied`) and no reconciliation difference is open.
  - A batch without an order ends as `no_orders` when it is prepared. No approval is asked, and the batch and its report keep the evaluation on record (owner, 2026-12-10). This qualifies D1, D4 and D10: such a batch has nothing to approve, its report carries no decision, and steps e to h do not run. The MVP's rule traded on 3.33 days a year in the sample of section 5's evidence for D9 and D14, so most weekly evaluations end this way.
  - A batch is `skipped` if the cutoff passes before sending. It is `stopped` if the run stops before any order is `planned`, for example after a recompute difference, the kill switch or a node that fails to start. A rerun before the cutoff prepares and approves a new batch.
  - Recovery marks as `stopped` any `prepared` or `approved` batch without `planned` orders whose run has ended, for example after SIGKILL.
- **Recovery runs first in every run** (step a), for the connected account, through ib_async rather than Nautilus:
  - Open orders come from the raw `reqAllOpenOrders` list, classified by each order's IB status. ib_async counts `Inactive` as done, so its `openTrades()`, `openOrders()` and `isDone()` hide orders that IB still holds (`order.py` line 395, `ib.py` lines 1058 to 1076; b). Recovery and the kill switch do not use them.
  - API executions cover the current day only, and IB lists completed orders for a limited time ([R7]; research note 18).
  - Older fills come from the Flex query, a Flex Trade Confirmation query. It carries Order Reference but holds trades only, not order status (research note 18). Each account has its own query and token. The query's period is set in IBKR's Client Portal and must cover the longest expected gap between runs. The period is also kept in configuration, because ib_async's Flex download takes only a token and a query id (`flexreport.py` lines 116 to 120; b).
  - Fills from all sources are merged by execution id. IB sends a correction as the same execution again, under an execution id that differs only after the final period. The same execution has the same `permId`, account, contract, side, shares and cumulative quantity. Recovery keeps only the highest revision. ib_async keeps both and counts both in `Trade.filled()` (`wrapper.py` lines 490 to 503 and 1346 to 1370; research note 15), so recovery does not use that sum.
  - The first matching row decides:

  | IB evidence | New state |
  |---|---|
  | Listed in open orders, any status including `Inactive` | `submitted` or `partially_filled`. Normal before the fill session; the run stops. After the fill session the owner uses the single-order cancel (section 4.4) |
  | Not open, and the next row does not apply yet | `submit_unknown`; the run stops |
  | Not open, and either IB's completed orders show it cancelled before its fill session, or its time in force has ended and a source covers the fill session | `filled` if the merged fills equal the order quantity; else `cancelled` if a cancel was recorded; else `expired`. Each carries the merged quantity, zero if none |

  A source covers the fill session when it holds all of the session's fills:
  - The API, while IB still lists the completed order and its executions add up to the order's filled quantity. This usually holds on the session day.
  - The Flex query, when the session date lies inside the report's period (`fromDate` to `toDate`) and the report was generated on a later day (`whenGenerated`). This usually holds from the next day. These report attributes are inferred (c) and tested in section 9.

  Fills already in the ledger are part of the merge, so a fill recorded earlier still counts when no IB source shows it today. Evidence that contradicts itself or the ledger goes to owner resolution before any row applies: merged fills above the order quantity, merged fills below the quantity the ledger already holds, and fills on an order that IB shows cancelled before its fill session. The second case means the merge left the ledger out or IB revised a fill downward; rule out the first before recording a resolution. A MOO order's time in force ends with its opening auction.
- **Fill merge.** Where the text above is silent, the code that merges fills does the following. The owner has not confirmed these readings:
  1. **Revision.** The part of an execution id after its final period is read as a number, and the highest number is the latest revision; leading zeros do not matter. An id that has a space in it, or does not end in a period and one to nine digits, is a contradiction, not a fill. Ids that differ in letter case are different executions.
  2. **What a correction keeps.** The merge compares what a stored fill has: the client order id, which stands in for the `permId`, the contract and the shares. Revisions of one execution that differ in any of them are a contradiction. Price and time may change. The account, the side and the cumulative quantity are not in the stored fill and are not compared. A combo order's fills per leg (section 8.4) would be refused as they stand.
  3. **Twice the same revision.** One revision with two contents is a contradiction, also when a later revision exists. Contents are the order, the contract, the shares, the price and the time, compared exactly; the source is not among them, and the same record from two sources counts once. Whether the API and the Flex query give one execution the same time and price to the last digit is not known (section 9); if they do not, every such order goes to the owner.
  4. **Scope.** The caller gathers the fills, the ledger's included. A contradiction anywhere in them stops the merge, also in another order's fills, and the error names the execution ids. The ledger stores fills the merge refuses, so a refused fill that was stored stops the merge in every later run until the owner resolves it.
  5. **Shares without a fill.** The merged quantity counts fills only. If an order's row counts shares as filled and no fill was stored for them, the merge comes out below the row, which recovery sends to owner resolution (the second case above). A run that crashes between recording a state and storing its fill leaves this behind.
- **Owner resolution.** When IB evidence cannot settle an order, the owner records an order-resolution event with the state, quantity and evidence. Besides contradictory evidence, three cases need it:
  - an unresolved order older than the configured Flex period;
  - Flex data without Order Reference, which is possible on paper (section 9);
  - more than one `permId` under one `orderRef`. The Nautilus adapter treats such IB orders as distinct (`execution/incarnations.rs`; b). The resolution names both IB orders, and an adjustment event explains any extra shares.
- **Never resent.** An order whose run crashed before sending ends `expired` once its time in force ends. Its approval has expired too, so the rebalance waits for the next evaluation day. Shortfalls from unfilled or part-filled orders are not chased. The next run's order formula covers them.
- **One unfinished batch per account.** No new batch starts on an account with an order in `planned`, `submitted`, `partially_filled` or `submit_unknown`, or with an open reconciliation difference. Paper and live do not block each other.
- **Ledger file.** The ledger is SQLite (D13). It holds batches with their targets and orders, fills, adjustment events, reconciliation differences and kill-switch records, with a row per order and batch state change. Each change is one transaction that checks the state model first. It has the fields of section 8.4. Reading IB and recording differences are not built yet. Where the text above is silent, the code does the following. The owner has not confirmed these readings:
  1. **What a batch fixes.** A batch is stored when it is prepared, with its capital, its snapshots, each strategy's target and price, and its orders with their client order ids, at most one order per instrument; none of these change afterwards. Step f compares against these orders. Blocked orders of the approval report are not stored, so the ledger cannot tell a batch whose orders were all blocked from one that needed none: both end as `no_orders` without a prompt. The owner was told that blocked orders are always shown; whether a report is enough when every order is blocked, including a blocked full exit that needs the owner to act (section 4.2), is open and is decided with the approval report. Its fill session is after its evaluation day, and its capital and every price are above zero and below 1E18.
  2. **Sending.** One transaction marks the batch `sent` and its orders `planned`. It is refused at or after the batch's cutoff, while the account's kill switch is set, and while the account has an unfinished order or an open difference. Several `prepared` or `approved` batches may exist on one account, and each can be sent once the orders of the one before are final.
  3. **Filled quantity.** The caller states it; the ledger does not derive it from the stored fills. It never goes down and never exceeds the order quantity. It is zero in `planned`, `denied` and `submitted`, above zero in `partially_filled` (up to the whole quantity while IB still lists the order, as recovery reports it), the order quantity exactly in `filled`, below it in `cancelled` and `expired`, and anything in `submit_unknown`. Recording the state an unfinished order already has adds an event row. An owner's update needs a note.
  4. **Fills.** A fill is stored once under its full execution id, with its own contract id, only for an order that was sent. The same id with another order, contract, quantity, price or time is an error; the source first given is kept. Fills are kept as evidence even beyond the order quantity, and every revision of an execution is kept; choosing between them belongs to the fill merge.
  5. **Order terms.** The order type is market, limit, market-on-close or limit-on-close; the time in force is the opening auction or the day. Market with the opening auction is MOO. The two close types are day orders. A limit price goes with the two limit types only.
  6. **IB ids.** They are stored only for an order that was sent, in one field for the venue order id. A client id never changes. A venue order id changes only from IB's order id to a `PERM-` id; any other change is refused, as the case for owner resolution. A final order may still receive its ids.
  7. **Cancel requests.** The first request's time is kept, an order that is final or was not sent takes none, and a request cannot be withdrawn.
  8. **Adjustment events.** Each has a source, a kind as free text, an evidence reference, and either an instrument with a signed share change or neither. A difference is closed by naming an adjustment event of the same account; the ledger does not check that the event explains it.
  9. **Kill switch.** Setting and clearing are both records with a reason; the last record written for the account decides.
  10. **The file.** One file may hold several accounts, paper and live. It is created once and opened afterwards; a missing or read-only file, another schema version, or tables, indexes or a journal mode that are not exactly the ledger's are refused, and the file is not changed. It uses SQLite's rollback journal, and a write waits five seconds for another connection before it fails with SQLite's own error and is undone, so a program that holds a read transaction open on the file can stop a run. A creation that is killed half-way leaves an empty file for the owner to delete.
  11. **What the run adds to a batch** (designed before it is built, for section 4.7). A batch records the configuration's version and hash, and one snapshot name for each instrument and series it was computed from, in place of the single snapshot name. Its first event may carry a note.
  12. **Batch ids.** The ledger gives out the next number for an account and evaluation day, one more than the batches already stored for them, and lists those batches. A helper builds the id as `qt-<label>-<evaluation day as YYYYMMDD>-<number>`; the label is 1 to 12 lowercase letters and digits from the configuration, must not be the account id in lower case, and must be used by one account only in a ledger file: two accounts sharing a label get the same id, and the second batch is refused when it is stored. The ledger itself accepts any id, as before.
  13. **Confirmations and the Flex comparison.** Each answer the owner gives to a question of the data checks is stored with its time, rule, the question and the answer, and the series and day if the question has them. An answer is tied to the account and its time, not to a batch, because it is given before a batch exists. Every closed batch counts as owing its comparison with the Flex query until an outcome is recorded for it: compared, nothing to compare, or waived and why. The run records the second at once for a batch without fills or one settled from Flex; a waiver, such as for a paper account without Flex, is the owner's.
- **Reconciliation** runs per account when a run closes a batch, and compares:
  - positions derived from the ledger with IB's positions;
  - for a batch closed from API data, its fills with the Flex trades at the next run, in quantity and price.

  The program has its own account (O3), so every position and order there should be in the ledger. Adjustment events count in every comparison. A difference stops new batches until the owner records an adjustment event that explains it, such as a manual trade or a split. The first run records opening positions the same way. Cash is read from IB for the checks and is not reconciled, with one exception: negative cash at IB is a difference. It clears only when IB's cash is zero or more again, after the owner deposits cash and records the deposit as an adjustment event.
  Where the text above is silent, the comparisons do the following. The owner has not confirmed these readings:
  1. **Ledger positions.** Each final order counts its row's filled quantity, bought or sold, on the order's contract; an order that was not sent counts nothing; every adjustment event adds its share change, whether or not it closed a difference. The stored fills are not summed, because an owner resolution settles a quantity without a fill. While any order of the account is unfinished the positions are not derived at all.
  2. **Position differences.** An instrument that one side does not list counts as zero there. A negative position is compared like any other. Share counts must be whole numbers.
  3. **Fills against Flex.** The comparison takes the fills that came from the API; the caller selects them, and nothing yet records that a batch was closed from API data. Each side is merged first and executions are matched without their revision, so a correction that only Flex shows is compared with what it corrects. A fill that one side lacks, or that differs in order, contract, shares or price, is a difference; time is not compared, and prices are compared as numbers, exactly. Whether the two sources give the same price to the last digit is not known (section 9).
  4. **Cash.** One amount is judged: below zero is a difference, zero is not. It is IB's `TotalCashValue` (section 4.8).
  5. **When it runs.** The text says "when a run closes a batch". A batch that ends `no_orders` never closes, so in most weeks nothing triggers a comparison, the Flex comparison "at the next run" included. Whether every run reconciles is open.
  6. **Splits.** A split is recorded as the share change it causes, which the owner works out; a change of contract id takes two events.
- **Drill.** Crash a run once before sending and once after, then rerun. The drill passes when no order was sent twice, each order reaches the state the table gives, and no new batch starts before then.

### 4.2 Pre-trade checks and recompute

- **Checks,** with limits in versioned configuration:
  - the instrument is on the program's list;
  - every target is zero or more, and no sell is larger than the position IB reports, so the program never sells short;
  - order value is under the per-order cap, except a sell that takes a position to zero, and the order count is under a cap;
  - the order is at least the minimum trade size, except a sell that takes a position to zero;
  - projected cash after the batch, with a cash buffer, is not negative.

  A failing order is left out and listed as blocked in the approval report (D10). The projected cash is computed without the blocked orders.

  Where the text above is silent, the code does the following. The owner has not confirmed these readings; the first three change what is sent once a strategy holds several instruments.
  1. **Cash shortfall.** When cash does not cover the buys, every buy is blocked and the sells go ahead. A rotation can then sit in cash until the next evaluation. The alternative is to send nothing.
  2. **Order cap.** When the batch would send more orders than the cap, nothing is sent, full exits included, until the owner raises the cap. A count equal to the cap is allowed, and orders blocked for another reason are not counted. The alternatives are to let full exits or all sells through.
  3. **Buffer on both legs.** Cash must not go negative when the buys fill dearer and the sells that fund them fill cheaper by the buffer rate. Section 4.6 ties the buffer to buys; this reading follows D16, where only a gap larger than the buffer leaves a debit. The alternative, a buffer on the buys only, blocks fewer rotations.
  4. **Values.** The caps and the minimum trade size are order values at the price used for share counts. A buy worth exactly the manual buy cap is blocked, as with the per-order cap.
  5. **Full exit.** A sell whose target is zero counts as a full exit also when part of the exit is already working at IB.
  6. **Working orders** are read as buys and sells separately.
     - A sell together with the sells already working may not exceed the position. It is blocked whole when a buy working in the same instrument pushes it past the position; the alternative is to sell what is held.
     - Buys already working count in the cash check, with the buffer and at the share-count price. Proceeds of sells already working do not.
     - When the buys already working cost more than cash and the sells to send cover, and there is no new buy, nothing is blocked or stopped. The plan reports the shortfall.
  7. **Stops.** Besides negative cash (section 4.1), the run stops with nothing planned on a short position, on working sells for more than is held, on an order or working buy without a price, and on a held or on-order instrument without a target. For the last one the alternatives are to leave the instrument alone or to block its order. An instrument off the list that needs an order is blocked when it has a price and stops the run when it has none.
  8. **Commissions** are not in the cash check.
  9. **Step f.** The comparison should cover the blocked orders as well as the orders to send, by instrument, side and quantity. A position that changed can show only as a newly blocked order. Nothing implements step f yet.
  10. **Limits and inputs.** The limits must satisfy minimum < manual buy cap <= per-order cap <= precautionary limit. Share counts above 10^12 and amounts of 10^18 or more, or with more than 12 decimal places, are refused.

  Buys must pass the cash check, so targets cannot be sized from the whole cash balance. A buy of cash divided by price, rounded down, is blocked whenever the cash left over is less than the buffer. With a buffer of 0.5% and prices from 50.00 to 700.00 in steps of 0.07, that is 921 of 9,286 prices (10%) for 5,000 of cash and 8,821 (95%) for 100,000 (a, `tests/unit_tests/orders/test_planning.py`, 2026-12-11). Targets are sized as the Capital item below says.
- **Per-order cap.** One value in versioned configuration, for buys and partial sells. Each batch's node gets it as `max_notional_per_order`, raised to the value of that batch's largest full exit if that is higher, because Nautilus applies the limit to sells too.
- **IBKR's precautionary limit** on order value is one value in versioned configuration, first set to the capital times a margin above one, and IBKR's setting is kept equal to it. It is the outer limit for every order, full exits included. The per-order cap must not exceed it, and the owner reviews both when the capital changes. A full exit worth more than the limit is listed as blocked in the approval report instead of being sent. The owner then raises the limit in IBKR's settings and in configuration, or sells in IBKR's apps and records an adjustment event. This limit holds only while the Gateway's "bypass order precautions for API orders" setting is off (section 6).
- **Capital** for share counts is, for the MVP, the smaller of a cap in the owner's local configuration and the account's net value. The owner chose this on 2026-12-11 to get the system running and has not settled it; the rule is one function, so that it can be replaced. The cap's amount is open (section 8.3) and stays out of the repository.
- **Weights and shares.** Where the text is silent, the code that turns a signal into share counts does the following. The owner has not confirmed these readings:
  1. **Two layers.** A strategy gives each instrument a weight, its share of the capital, and knows nothing about the account; the capital rule above says how much money that is.
  2. **Shares.** The capital times the weight, divided by the price raised by the cash buffer rate, rounded down. Such a buy passes the cash check when one instrument is traded, no order is working, and the capital is no more than the cash plus the shares held at the same price (a, `tests/integration_tests/test_sizing_and_cash_check.py`: 3,000 random accounts with a weight of 1, prices 50 to 700, a rate of 0.5% and limits set out of the way, 2026-12-11). Outside that it can be blocked, never overspent: when the net value was taken at a higher price than the sizing price, when a sell is working, or when one instrument is exchanged for another.
  3. **Weights.** From 0 to 1; a strategy's weights add up to 1 at most, and it has one weight per instrument. A weight of 0 gives a target of 0 shares, which is what sells a position.
  4. **Several strategies.** Each strategy's weights apply to the whole capital, and their targets are added per instrument, so two strategies at a weight of 1 ask for twice the capital and only the cash check stops them. How the capital is divided between strategies is open (section 8.4).
  5. **Net value.** It is IB's `NetLiquidation` (section 4.8). A net value of zero or less is an error.
  6. **What the cap does each week.** While the net value is the smaller, the target moves with the price and a held position stays within a share of it. While the cap is the smaller, the target is a constant value: after a 1% rise about 1% of the shares are sold, after a fall they are bought back, and the proceeds sit as cash. With a cap of 100,000 and a price of 500 the target is 199 shares; at 505 it is 197 and at 495 it is 201 (a, `tests/unit_tests/strategy/test_targets.py`). The owner was told of this and keeps it for the MVP (2026-12-11).
- **Fixed at approval:** targets, prices used for share counts, capital. **Re-read at step f through ib_async:** account id, positions, open orders, cash. The checks rerun, and the same order function recomputes the orders. Any difference in instrument, side, quantity or order type stops the batch. The comparison uses the ledger's approved orders, because Nautilus reads IB's MOC and LOC orders back as plain market and limit orders ([R4]).
- **Send order.** Sells before buys. Any outcome other than IB's acknowledgment, such as a denial or a rejection, stops further sends.
- **Cash.** Nautilus registers IB accounts as margin accounts with no margin requirement for equities, so it never refuses a buy for lack of cash (IB adapter `factories.rs` line 184, `model/src/instruments/equity.rs`; b). The projected-cash check above is the only one.
- **Manual target (O7).** An explicit command-line argument replaces the rule's target with the owner's, on paper or live. The batch is marked as manual in the ledger and the approval report. Its buys are held to a separate low cap and must meet the minimum trade size. Its sells are not held to that low cap. A manual run may start between any session's close and the next cutoff, with that close as its evaluation day. It is never combined with an approval-skipping run.

### 4.3 Approval expiry

An approval is valid for one named session and only until its submit cutoff. The node starts, connects and loads its prices first. The cutoff is then checked before the orders are written as `planned`, with a margin for sending, and again inside the node before each order is sent. An order not sent by the cutoff stays `planned` and ends `expired`, and the rebalance is skipped (O6). The cutoff is configured conservatively until the cutoff test in section 9. There is no forced delay before approving (owner, 2026-12-08).

### 4.4 Kill switch and single-order cancel

- **Kill switch.** A flag per account in the ledger, checked before every submit. Setting it runs an ib_async tool, separate from Nautilus:
  1. If a run holds the account's run lock, the tool sends SIGTERM to the process id in the lock file, then SIGKILL after a short timeout. Before each signal it checks that the lock is still held, so a reused process id is never signalled. The tool then holds the run lock until the tool finishes.
  2. It reads the raw open-order list for the account. It cancels every program order, meaning one whose `orderRef` carries a program batch id, in any IB status. Each cancel is recorded first and sent with the client id in IB's open-order record.
  3. It reads the list again and cancels any program order that has appeared. It stops when two reads, at least the acknowledgment timeout apart, show no program order working, or when a time limit passes. An order sent just before the kill can take that long to appear. A cancel counts only when IB's list no longer shows the order.
  4. It reports the result. If an order is still working, or any order of the account is still `planned` or `submit_unknown`, it says it cannot confirm, and the owner uses the manual fallback.
- **Clearing** is a separate command. It waits for the account's run lock. It then checks that no program order is open on that account and that recovery has nothing unresolved, and records the clearing with the owner's reason.
- **Single-order cancel** uses the same tool for one named order without setting the flag. It waits for the run lock instead of ending a run.
- **Limits.** The kill switch needs IB Gateway logged in, and between runs nothing reacts by itself. MOO orders cannot be cancelled after the exchange cutoff, for example 09:29 ET on NYSE Arca (research note 18). That IB lets the tool cancel orders placed under the same client id by an earlier process is inferred (c) and tested in section 9.
- **Manual fallback.** Cancel in IBKR Mobile or Client Portal with a second username. A login with the Gateway's username can stop the Gateway from reconnecting (research note 15).
- **Drill.** Start with no order of the account left `planned`, then set the flag. The drill passes when IB shows no program order working, the next run sends nothing, and the first run after clearing proceeds.

### 4.5 Nautilus node

- **Lifetime.** One node per batch, started at step g inside the run's process, with no persisted cache. Ending the run's process therefore ends the node. The run gives it the approved orders, the cutoff and the account id, and loads the latest bar from the snapshot as its price. The run writes each acknowledgment to the ledger as it arrives. It stops once every order is acknowledged or a timeout passes. Under D5's fallback it stays until the orders are final. A run that loses its connection stops, and recovery settles its orders.
- **No resubmission.** IB Gateway's setting `maintainAndResubmitOrdersOnReconnect` is turned off. It resends orders after a reconnect, which could send an order after the run has given up on it (research note 15).
- **Startup.** Startup reconciliation only queries IB. It does not cancel, modify or submit orders (`crates/live/src/execution/manager.rs`; b). Our code never reads Nautilus's positions or cash.
- **Submitting strategy.** One small strategy in the node submits the approved orders with their `client_order_id`s, in the send order of section 4.2. Before each order it checks the cutoff and the kill switch flag, and it waits for `OrderAccepted` before sending the next. Any other outcome stops the sending.
- **No market exit on stop.** The strategy's `manage_stop` stays off, which is Nautilus's default. When on, stopping a strategy cancels its orders and closes its positions, which would cancel the resting MOO orders (`crates/trading/src/strategy/config.rs`; b).
- **Client id.** All steps use one client id, one connection at a time, because the adapter cancels or modifies only orders of its own client id ([R7]). The client id must not be a multiple of 1000 (`execution/core.rs` line 482; b). IB refuses an order id at or below one the same client id used before (error 103). After a long gap with no open order, the adapter may start below that id (Nautilus `docs/integrations/interactive_brokers.md` lines 34 to 41; b). IB then rejects the order; it does not duplicate it. Section 9 tests this. If it happens, the owner configures a new client id, and the ledger keeps the client id per order.
- **Price for market orders.** Nautilus's risk engine refuses a market order without a cached quote, trade or bar ([R8]), so the node loads a price for each instrument before submitting. The risk engine is not bypassed, which would also turn off `max_notional_per_order` ([R8]).

### 4.6 Data

![Price data checks: download, basic checks, snapshot comparison, dividend steps, yfinance cross-check, store](images/data-checks.svg)

- **Series.** IB's daily `TRADES` bars are adjusted for splits but not for dividends, and IB has no fully unadjusted type ([R2]; research note 01). `ADJUSTED_LAST` is adjusted for both and anchored to the download date ([R2]). Signals and backtests use `ADJUSTED_LAST`. Share counts use the latest `TRADES` close.
- **Snapshots.** IB rewrites both series after a split and `ADJUSTED_LAST` after every dividend. Each download is therefore a full-history snapshot, named by download time and content hash. It becomes the current series, and the previous snapshot is kept. Appending to an older series would add a false jump at each ex-dividend date. Snapshots are written to a temporary file and renamed, because paper and live runs may download at the same time. Each batch and backtest records its snapshot.
  The files are Parquet (D13). pyarrow reads and writes them and polars computes (owner, 2026-12-11). Where the text is silent, the store does the following. The owner has not confirmed these readings:
  1. **Content.** One file per download of one series of one instrument holds the day and the open, high, low and close of every bar, oldest first, compressed with zstd, in one fixed schema of dates and decimals. Volume is not stored, so a later Nautilus catalog copy has none. Prices are decimals with six places, above zero and below 10^12; a price that six places would change is refused. ib_async 3.1 hands prices over as decimals parsed from what IB sent, not as floats (`objects.py`, `BarData`; b), so how many places IB sends decides whether any rounding is needed at all; section 9 measures it.
  2. **Name.** `<contract id>-<series>-<download time in UTC>-<SHA-256 of the content>.parquet`. The hash covers a format version, the instrument, the series and every stored value, not the download time. A batch records the name. A change of the format version makes every older file fail its hash.
  3. **Current.** The current series is the file with the latest download time in its name; there is no separate pointer. A download whose time is not later than the newest stored one is refused, so that every stored download did become current. Writing the same download again reads the existing file back and leaves it alone.
  4. **Reading.** A file is refused when its name is not of that shape, its schema is not exactly the store's, its content does not hash to the name, or its bars fail the checks below. Files with other names, folders and links are passed over.
  5. **Bars.** At least one; days must increase; each bar's open and close must lie within its low and high. Whether a session is missing is for the checks, which know the calendar. The store cannot tell a checked download from an unchecked one.
  6. **Housekeeping.** Nothing prunes old snapshots, and a writer that is killed leaves a `.writing-*.tmp` file behind, which nothing reads. The folder is not flushed to disk after the rename.
  7. **pandas.** The store and its tests do not use pandas. yfinance returns pandas frames, so its reader will convert them.
- **Checks** run in step b as the diagram shows, and a failure stops the run. Two cases go to the approval report instead:
  - yfinance cannot be reached. The report carries a warning (O4).
  - `TRADES` was rescaled and yfinance could not confirm a split. The owner must confirm the split before approving.

  A rescale of `ADJUSTED_LAST` must be explained by that split or by a new dividend step. The snapshot comparison skips bars that may not have been final when the previous snapshot was taken.

  The rules below say how each check of the diagram decides. They are the design for the checks module, written before it is built, and the owner has not confirmed them. Every limit is a value in versioned configuration with no default in the code; the values are open. They were tried on synthetic series before being written (c, design review of 2026-12-11; multiplicative back-adjustment assumed, which section 9 tests).
  1. **Basic checks, on each series.** The last bar is the evaluation day's. The bars' days are in increasing order and are exactly the exchange's sessions from the first bar to the evaluation day, so a missing session, an extra day, a repeated day and a bar after the evaluation day all fail. Every close is above zero. `TRADES` and `ADJUSTED_LAST` have the same days. The calendar reaches back to 1990 for this.
  2. **Jumps, on both series.** A close fails when it differs from the close before it, as a share of that close, by more than the *largest daily move*. Nothing explains a jump away, so the limit must be wider than any real day; it is set from the first snapshot's own history. A `TRADES` dividend drop is far inside such a limit.
  3. **Last snapshot, on each series.** With no previous snapshot of both series there is nothing to compare, and the report says so. Otherwise every day of the previous snapshot must be in the new one, except that the new history may start later; at least a *smallest overlap* of common days is needed. The previous snapshot's last bar is left out of the comparison, because it may not have been final; if it changed by more than the rescale tolerance, the report says so, since it sized the last batch. Over the other common days the ratio of the new close to the old must be the same on every day, within the *rescale tolerance*. For `TRADES`, a ratio of 1 means unchanged, and any other uniform ratio is a split, which yfinance or the owner must confirm. For `ADJUSTED_LAST`, the ratio must equal the `TRADES` ratio times, for each dividend step of rule 4 dated after the previous snapshot's last bar, one minus its implied yield. A ratio that is not uniform, or not that product, fails.
  4. **Dividend steps.** For each day the ratio of the `ADJUSTED_LAST` close to the `TRADES` close is taken. Where it rises from one day to the next by more than the rescale tolerance, the later day is an ex-dividend date with an implied yield of one minus the earlier ratio over the later. Each step is listed in the report. A step whose yield is above the *largest dividend yield* fails, and so does a ratio that falls by more than the rescale tolerance. A new step, one dated after the previous snapshot's last bar or on the evaluation day, needs yfinance or the owner to confirm it, like a split. The yields that explain an `ADJUSTED_LAST` rescale come from the same download, so without that rule a corrupted history could bring its own excuse; and a wrong `TRADES` close on the evaluation day, which sets the share counts, looks like a step.
  5. **yfinance.** Its answer counts only if it has the evaluation day and every session since the previous snapshot's last bar; otherwise it is no answer. Its closes, which are adjusted for splits and not for dividends, are compared with the `TRADES` closes day by day, within the *price tolerance*, over the days both have. Its dividend dates over those days must be the ex-dividend dates of rule 4; amounts are not compared. A split it reports after the previous snapshot's last bar confirms a `TRADES` rescale when the ratios agree. A rescale with no split reported in that span waits for the owner, also when Yahoo dated the split earlier; a split reported with another ratio, or with no rescale, fails. A close that is not a positive number fails. No answer from yfinance is a warning (O4), and then a `TRADES` rescale and every new step wait for the owner.
  6. **Outcome.** The checks return every failure and warning with its rule, series, day and a sentence giving the value seen and the limit; the dividend steps; any rescale with what confirmed it; and how many days were compared. They do not stop at the first failure, so that the report can show all of them. One verdict follows: stop if there is any failure; otherwise ask the owner if anything waits for confirmation; otherwise proceed. A download that failed is not stored, so it never becomes the baseline of the next comparison.
  7. **Open.** A real event can fail these rules for good: a dividend IB applies late, a special dividend above the yield limit, a closure the calendar lacks. Only loosening a limit for every day clears it. Whether the owner may clear one named failure for one run, as for a split, is not decided. Nor is when a download with an unconfirmed split is stored. A finding is named by its rule, series and day only, so there is nothing more exact to clear yet. A dividend smaller than the rescale tolerance makes no step, and yfinance listing it would then fail every run. The rescale tolerance depends on how many decimals IB delivers in each series, which section 9 measures: with six places, rounding moves a ratio by less than one part in a million and a tolerance of one in 100,000 still catches a 0.1% error in one bar; with two places it could not.
- **yfinance** runs with `auto_adjust=False` and `repair=False`. Its defaults return dividend-adjusted or repaired closes (research note 12). By default it does not retry or back off on HTTP 429, so failed requests are expected. The owner accepts that automated use conflicts with Yahoo's terms for this low-volume check (D8).
- **Calendar.** An exchange calendar library defines rebalance days, sessions, holidays and early closes (research note 12). Weekly evaluation uses the week's last trading day. A run after the cutoff prepares no batch (O6). The library is `exchange-calendars`, used for scheduling, backtests and tests. Before orders are written, the run also checks the fill session against the trading hours IB reports; if the two disagree, no order is sent and the owner looks (owner, 2026-12-11). A static calendar cannot know a closure announced after its release, and IB's hours alone cannot serve a backtest.

  Where the text above is silent, the code does the following. The owner has not confirmed these readings:
  1. **Calendar details.** The library is pinned to one release and its `XNYS` calendar is used. It brings pandas and numpy (about 70 MB installed) and has no type information, so the repository carries a stub for the calls used. The calendar is built from the first session of 1990, before the first bar of any instrument named here, to one year ahead of today. The tests name nine past special closures and pin the number of sessions in each year from 1990 to 2025; they cannot detect a new closure.
  2. **The check against IB.** IB's hours are read from the contract details, and section 4.8, reading 7, says what is compared. The comparison is built; the run that calls it is not.
  3. **Week.** A week runs Monday to Sunday, so its last trading day is the last session before the next Monday.
  4. **Boundaries.** The window opens at the moment of the evaluation day's close. At the moment of the cutoff, the cutoff has passed.
  5. **Cutoff.** The cutoff is the fill session's open less a configured lead; a lead of two minutes gives 09:28 ET for a 09:30 open. The lead's value is not chosen yet (section 9). A lead that puts the cutoff at or before the evaluation day's close is an error.
  6. **After the cutoff.** Until the next evaluation day's close, the schedule still names the same rebalance and marks its cutoff as passed, whether or not a batch was sent in time.
  7. **Signal.** The signal function compares the evaluation day's close with the mean of the last N closes given, that close included, as research note 10 did with N = 210; nothing passes it 210 yet. A close equal to the mean is not above it. Fewer than N closes, or a series whose last close is not the evaluation day's, is an error. The function does not check that no session is missing; that belongs to the data checks.
  8. **Monthly.** No monthly evaluation day is defined; the code has daily (every session, also used by a manual run) and weekly only.
- **Cash.** Buys are sized at the evaluation close and fill later, so a cash buffer is kept. A Nautilus prototype used 0.5% without measuring the need (a, `research/prototypes/04-backtest-engines/nautilus/toy_nautilus.py`).

### 4.7 The run command

This is the design for the command that joins the modules into one rebalance, written before it is built. Sections 4 to 4.6 say what a run must do; this section says how the program is put together to do it. The owner has not confirmed it. A review traced five runs through it against the code (a normal week, a week without orders, a run after the cutoff, a crash after the orders were planned, and the later settling run) and the text below is the second version (c, design review of 2026-12-11).

- **Command.** The owner starts `python -m quant_trading run --config <file>` (D12). A run settles what earlier runs left before it looks at a new rebalance, and `python -m quant_trading settle --config <file>` does only that first part, for a look at fills without touching a rebalance. The owner left the choice between one command and two to the developer (2026-12-11); this keeps one habit for the weekly run and gives the settling a command and an exit status of its own. `--manual-target <contract id>=<shares>` replaces the rule's target (O7); such a run takes every session as an evaluation day. The commands of sections 4.1 and 4.4 (`kill`, `clear`, `cancel`, `resolve`, `adjust`) get their own design when they are built.
- **Four ports.** The run reaches the outside only through four interfaces, so that a test can replace each:
  - `Broker`, over ib_async: connect and disconnect, with the one client id; the accounts the Gateway manages; positions, cash and net value; the raw list of open orders; completed orders with their status, filled quantity and `permId`; today's executions; both daily series of an instrument; the trading hours of a session; the Flex report with its trades, its period, its time of generation and whether it carries Order Reference.
  - `Submitter`, over the Nautilus node: start for one batch with the client id, the prices from the snapshot, the per-order limit of section 4.2 and a way to read the kill switch; submit one order and report whether it was acknowledged, denied or left unknown; stop.
  - `Yahoo`: closes, dividend dates and splits of an instrument, or no answer.
  - `Clock`: the time.

  The real ones are built only by `quant_trading.__main__`. Simulated ones live with the tests; a test starts the same run through a small command of its own under `tests/` that hands them over. No flag, environment variable or configuration value selects them, and a repository test keeps `src` from importing `tests`.
- **Who orders the sending.** The run, not the `Submitter`, sends the sells first, waits for each acknowledgment, checks the cutoff and the kill switch before each order, and stops at the first order that is not acknowledged (section 4.5). The simulated end-to-end tests therefore exercise these rules.
- **Steps.** The letters are those of the rebalance diagram.

  | Step | What the run does | Built from |
  |---|---|---|
  | a | Takes the run lock and opens the ledger. Connects and checks that the Gateway manages exactly the configured account. Recovers every unfinished order from the broker's evidence and the merged fills; stops the prepared and approved batches of ended runs. | `run.lock`, `ledger.store`, `orders.recovery`, `orders.fills` |
  | | If an order is still unfinished, stops here: it rests at IB or needs the owner. Otherwise reconciles positions and cash, closes the batches that are finished, and stops on an open difference. Then, and only then, stops if the kill switch is set. | `ledger.reconcile`, `ledger.store` |
  | | Finds the rebalance; if its cutoff has passed, the run ends here, having settled what there was. | `run.schedule` |
  | b | Downloads both series and asks yfinance. Runs the data checks. On a failure, writes a run report and stops, storing nothing. If the checks ask for the owner, asks now, each question named; a no stops the run. Only then stores the snapshots. | `data.checks`, `data.snapshots` |
  | c | Reads positions, open orders, cash and net value. Computes the signal, the capital and the targets. | `strategy.signals`, `strategy.targets` |
  | d | Computes the orders and applies the pre-trade checks. Stores the batch as prepared, or as `no_orders`, with its targets, orders, snapshots and the configuration's version. | `orders.planning`, `ledger.store` |
  | e | Writes the batch report; asks the owner; records approved or rejected with the time; appends the decision to the report. | the report, below |
  | f | Reads the account again and recomputes from the stored targets. Stops the batch if any order differs from the stored ones in contract, side, quantity, order type or time in force, or if the set of blocked orders differs from step d's. Checks the fill session against IB's hours. Asks the kernel that the run lock is still held. | `orders.planning`, `run.lock` |
  | g | Starts the `Submitter`; if it does not start, the batch is stopped and no order was planned. Checks the cutoff less a send margin. Marks the orders planned and the batch sent in one step. Sends them as said above, recording each result as it arrives. Stops the `Submitter` and disconnects. | `ledger.store` |

  Step h is the next run's step a.
- **Reports.** A run that fails a data check writes a run report with every finding. A batch gets one Markdown file named by its batch id: paper or live and whether the target was manual; the evaluation day, fill session and cutoff in Eastern time; holdings, cash and net value; each strategy's signal and target; the orders with their values; the blocked orders with their reasons; the warnings and dividend steps of the data checks and what the owner confirmed; the configuration's version; and, appended, the decision. Reports hold amounts and are never committed.
- **Approval.** A batch with no order gets its report and no question. Otherwise the run prints the report's path and asks the owner to type the batch id; anything else, and the end of input, rejects. A rejected batch keeps its record, report and snapshots.
- **Batch and order ids.** A batch id is a label for the account from the configuration (such as `paper`), the evaluation day and a counter that the ledger gives out, behind a fixed prefix that marks the program's orders at IB (section 4.4). It never contains the account id, because it travels in order references, file names and reports.
- **Configuration.** One TOML file per account, every value required: `mode`, paper or live; the account id and its label; the Gateway's host, port and client id; the folders for the ledger, the run lock, the snapshots and the reports; each instrument's IB contract and Yahoo symbol; the strategy with its id, instrument, window, frequency, order type and time in force; the capital cap; the limits of section 4.2; the cutoff lead, the send margin and how long to wait for an acknowledgment; the limits of the data checks; the Flex period. In paper mode the checks of section 9.1 apply to the account id, the port and the managed accounts. The Flex token and query id come from the environment. The file carries a version number that the owner raises with every change; each batch records the version and the file's hash. The configuration file and the reports live inside the repository's directory, in folders that git ignores (owner, 2026-12-11). The run asks git and refuses a configuration, ledger, snapshot or report path inside the working copy that is not ignored.
- **Endings.** Every way a run ends has one line on the screen, a batch state if a batch exists, and an exit status: 0 for sent, for nothing to do, and for a run that only settled; 1 for stopped by a check, a failure, a rejection, an order still resting or the kill switch; 2 for wrong usage or configuration.
- **What the built modules still lack.** These come before the run, each as its own change:
  - nothing decides when an order's time in force has ended and a source covers its fill session, from the clock, the calendar and the broker's answers.
- **Waiting on the paper tests.** How long IB lists completed orders; the Flex report's fields and whether paper has it at all; when a bar is final; what the node reports for an acknowledgment. A planned order that was never sent settles only through Flex; without Flex on paper it needs the owner each time.
- **Open.** Whether the history is downloaded in full or from a fixed first day. That reconciliation runs in every run, which settles the open point of section 4.1 in passing. That a batch whose orders were all blocked gets no question (section 4.1).

### 4.8 Reading IB

This is the `Broker` port of section 4.7 as built, without the Flex report, which waits for its paper test (section 9). The port and its records are in `quant_trading.broker.port`, the ib_async implementation in `quant_trading.broker.ib`, and the simulated one in `tests/simulation/broker.py`. Nothing connects to IB in CI. The owner has not confirmed the readings below.

| Read | From ib_async | Returns |
|---|---|---|
| `connect` | `connect` with nothing fetched at startup | Nothing; refuses unless the Gateway manages exactly the configured account |
| `account_summary` | a new `reqAccountSummary` each time | `NetLiquidation`, `TotalCashValue` and `SettledCash` with their one currency, and the account type |
| `positions` | `reqPositions` | Shares per contract id; a closed position's zero row is left out |
| `open_orders` | `reqAllOpenOrders`, the raw list (section 4.1) | Each order's reference, ids, contract, side, quantity, type, time in force, status and filled quantity |
| `completed_orders` | `reqCompletedOrders`, manual orders included | The same record |
| `executions` | `reqExecutions` for the account | Each execution's id, order reference, ids, contract, side, shares, cumulative quantity, price and time, every revision |
| `daily_bars` | `reqContractDetails` by contract id, then `reqHistoricalData` with an empty end and regular hours | Bars for the snapshot store, a number of years back |
| `trading_hours` | `reqContractDetails` | IB's liquid hours and trading hours as spans and closed days, in the contract's time zone |

1. **A failed read is never an empty answer.** ib_async answers a refused request with an empty list and a timed-out history request with no bars (`ib.py`, `RaiseRequestErrors`; b), which would read as "no orders". The broker turns on `RaiseRequestErrors`, sets a timeout on every request and refuses an empty history. Every failure is one error type that stops the run. Its text names the read and IB's error code, never IB's message or an account id.
2. **One account.** Section 3 says reads are filtered by the account id. The broker is stricter: a position, order or execution that names another account, or none, stops the read, because the Gateway manages only the configured account and a dropped open order could be sent twice. Summary rows of other accounts are passed over. Whether IB names the account on every completed order is not known (c); `reads all` shows it.
3. **Whole shares.** IB sends share counts as decimals. A fraction, a negative order quantity and a count beyond the program's bounds stop the read. A short position is returned for the checks of section 4.2 to stop on.
4. **Orders.** A side other than `BUY` or `SELL`, and an order without a status, stop the read; so one odd order placed by hand stops every run until it is gone, the kill switch's read included. An open order must give its quantity. A completed order may give zero or none, because IB is said to report zero there (c); recovery reads its filled quantity, which may also be missing.
5. **Figures.** The three figures must each appear once, as finite numbers in one currency. The net value is `NetLiquidation` and the cash is `TotalCashValue`, the usual pair for a margin account (D16); `SettledCash` matters to a cash account and is read for the report only. The developer chose this on 2026-12-12, after the owner asked not to be consulted on choices that come with a recommendation. The summary is requested anew for each read, because a live subscription is refreshed only every three minutes (ib_async `accountSummary`; b).
6. **Bars.** The contract is the one IB returns for the contract id alone, on the exchange IB names. A bar whose day is not a plain date or that lacks a price stops the read. How far back to ask is the caller's (section 4.7, open).
7. **Hours.** IB wrote SPY's hours on 2026-12-12 as `20261212:CLOSED;20261214:0930-20261214:1600;...` with the zone `US/Eastern`, for seven days (a, `hours show`). A span can start on the evening before and end on another day: the liquid hours gave the following Friday as `20261217:2100-20261218:2000`, with no `0930-1600` entry of its own. An entry of any other shape, overlapping spans and an unknown zone stop the read. The calendar check of section 4.6 therefore cannot require a liquid span equal to the session. The fill session agrees with IB when IB's liquid hours reach its day, do not list the day as closed, and one liquid span holds the whole session from the calendar's open to its close (developer's choice, 2026-12-12, on the same footing as reading 5). This catches a closure and a close that IB has earlier than the calendar. It misses an early close on a day IB folds into a longer span, and a session IB has longer than the calendar. `TradingHours.session_mismatch` gives the reason; calling it before orders are written belongs to the run.
8. **The simulated IB** keeps its state in one JSON file and loads it on every read, so another process can change it between reads (section 11, layer 2). It returns the port's records directly and reads hours through the program's parser. It can be told which reads fail. It does not yet take orders; that comes with the simulated `Submitter`.
9. **Not built.** The Flex report; cancelling, for the kill switch; turning these records into `IbEvidence` and fills for recovery; the run's call of the check of the fill session.

## 5. Decisions

| ID | Topic | Decision | Date | Rejected |
|---|---|---|---|---|
| D1 | MVP endpoint and host | Paper first, then live; the owner approves every batch. Unattended trading after the MVP. Runs on this Mac or an always-on home machine, no macOS-only dependencies. Weekly manual login with 2FA is acceptable | 2026-12-06, rev. 12-08 | none |
| D2 | Layering | Target positions are the seam (section 3) | 2026-12-06 | Framework does everything; target function inside a framework strategy; self-written submitter; one strategy across frameworks |
| D3 | Framework | NautilusTrader 2.x submits orders. Under D5, our recovery reads fills through ib_async | 2026-12-06, rev. 12-08 | LEAN |
| D4 | Modes | The program always submits. Manual mode: after the owner approves each batch. Automatic mode: approval skipped by rule; not in the MVP | 2026-12-08 | Owner submits a TWS basket CSV |
| D5 | One batch | Recover, prepare, approve, recompute, submit, wait for acknowledgment, disconnect; a later run settles (section 4). Conditional on the paper tests; fallback is an in-session day order | 2026-12-06, rev. 12-08 | Staying connected until the fill; approve and submit as separate steps; a process running across days |
| D6 | Control rollout | Tiers in section 6 | 2026-12-06, rev. 12-08 | none |
| D7 | Backtest | Nautilus backtest with our target and order functions. Adjusted prices stand in for dividends. The wrapper swaps auction orders for market orders and feeds each daily bar as flat open and close points. It holds an opening-auction order until the next open point, and a closing-auction order until the next close point. Built for strategy research, not the MVP. Accepted only if it reproduces research note 10's results within a few bp a year and parameter sweeps finish within a time the owner sets. Otherwise the alternatives in O2 are reconsidered | 2026-12-07, rev. 12-08 | Self-written backtest ledger; vectorbt; bt |
| D8 | Price data | IB for history and live signals through our ib_async script (`ADJUSTED_LAST`, `TRADES`); yfinance as an automatic cross-check only (O4) | 2026-12-07 | Tiingo; paid data; yfinance as a source |
| D9 | Fill timing | Signals from the evaluation day's close. Next-day open (MOO/LOO) and close (MOC/LOC) both supported; each strategy picks one by backtest | 2026-12-07 | Fill at the signal day's close (deferred) |
| D10 | Approval | On the command line, with a Markdown approval report per batch: holdings, targets, orders, blocked orders, decision | 2026-12-07 | Local web page; phone message |
| D11 | Notifications | None in the MVP; the command line, logs and reports | 2026-12-07 | Email or push (before automatic live) |
| D12 | Trigger | The owner runs the command | 2026-12-07 | cron or launchd (before automatic live) |
| D13 | Storage | SQLite ledger; Parquet price files; a Nautilus catalog copy only for backtests, rewritten from the snapshots | 2026-12-07 | QuestDB |
| D14 | MVP strategy | SPY 210-day moving average: hold SPY above it, else cash. Weekly; MOO at the next open (O1). Plumbing only, not a recommendation | 2026-12-07 | none |
| D15 | Done criteria | Section 7 | 2026-12-07, rev. 12-08 | none |
| D16 | Account type | The program's live account is a margin account. A sell's proceeds can then pay for a buy in the same batch (c). The pre-trade checks (section 4.2) keep planned cash from going negative and forbid short sales, so the program does not plan to borrow. An opening gap larger than the cash buffer can still leave a small debit, which reconciliation reports | 2026-12-09 | Cash account |
| D17 | Language | Python for all of our code, on Python 3.15. NautilusTrader 2.x supports Python 3.13 to 3.15 (b, Nautilus `README.md`), and ib_async 3.x supports 3.11 to 3.15 (b, ib_async `README.md`). If another dependency has no 3.15 build when the environment is set up, the project falls back to 3.14, then 3.13 | 2026-12-09 | Python with the Nautilus strategy in Rust; all Rust, which would mean writing our own IB client |

### Evidence

- **D2.** pysystemtrade, LEAN (`PortfolioTarget`), QuantRocket Moonshot and qlib all compute orders from targets at execution time (b). Lumibot's unified order API emulates some order types only while the program runs. StrateQueue had a position desync (#31), and its signals agreed across engines only 61% to 82% of the time (#15) (b). Moonshot and Nautilus put strategy or batch ids in IB's `orderRef`. Research note 20.
- **D3.** Among 10,000+ star repositories that trade live at IBKR, only Nautilus and LEAN fit (research note 19). Nautilus supports MOO, MOC, LOO and LOC, writes `orderRef`, and has per-order value caps. It cannot cancel orders placed outside it ([R7]). LEAN does not write `orderRef` (#255), ignores TWS fills (#264) and can lose fills in a disconnect (#249). Its IB module sends machine and user details for a licence check (research note 18). Nautilus 2.0 was at rc10 with eight open IB issues. Recheck both before the first live run.
- **D7.** Nautilus does not book equity dividends in backtests (c09af0c; b). Its matching engine rejects at-the-open and at-the-close orders ([R5]). Without a latency model, a market order sent while bar N is processed fills at bar N's close, at the same timestamp (`crates/backtest/src/engine.rs` lines 1069 to 1083, `exchange.rs` lines 1001 to 1006; b). Splitting bars alone therefore fills at the signal day's close, so the wrapper holds each order. A fixed latency fails across weekends and holidays (a, model, 2026-12-08). The wrapper has not run in Nautilus (c). A self-written engine matched bt within 2.3 bp a year (a, research note 04); the owner rejected it as reinventing the wheel.
- **D8.** The Nautilus IB adapter requests only `TRADES` bars, because `AdjustedLast` is not wired ([R1]). `ADJUSTED_LAST` needs an empty end date and is "up to now" ([R2]). IB has no delisted securities, so IB-only backtests have survivorship bias. IB's pacing limit is 60 requests per 10 minutes ([R3]). yfinance is not used as a source for three reasons: Yahoo's terms §2(d)(ix) forbid automated collection, it has no delisted ETFs, and it does not back off on HTTP 429 (research notes 01 and 12). ib_async 3.0.0 (2026-12-02) needs IB Gateway 10.51 or later, and 2.x is unsupported after December 2026 (b).
- **D9 and D14.** SPY 210-day rule, 1993-12-02 to 2020-12-31, 5 bp one-way cost (a, research note 10):

  | Evaluation | Order days per year | Cost drag (pp/yr) | Sharpe, next open | Sharpe, next close | Return, close minus open (pp/yr) |
  |---|---|---|---|---|---|
  | Daily | 6.58 | 0.36 | 0.52 | 0.59 | +0.95 |
  | Weekly | 3.33 | 0.18 | 0.51 | 0.50 | −0.03 |
  | Monthly | 1.18 | 0.07 | 0.65 | 0.67 | +0.22 |

  No Sharpe difference is significant (Jobson–Korkie, p ≥ 0.09 in every comparison). For the monthly rule, the choice of day within the month moved Sharpe between 0.46 and 0.69 (a, research note 17). One slow signal does not rank frequencies for other strategies.
- **D13.** DuckDB can query the Parquet files later without migration. QuestDB is an always-on server, which is heavy for a few thousand bars. In the Nautilus catalog, adjusted and `TRADES` bars share one bar type, and overlapping writes fail ([R9]).

## 6. Control rollout

| Done before | Controls |
|---|---|
| First paper run | The automated tests of section 11, layers 1 to 3; disconnect and fill read-back tests (section 9), with D5's fallback if either fails; IBKR precautionary settings on the paper account, with the bypass setting off; IB Gateway 10.51 or later; the Flex query; data checks; versioned limits; minimum trade size and cash buffer; approval expiry and a conservative cutoff; the run lock; Gateway's resubmit-on-reconnect setting off; dedup id in `orderRef` and IB ids in the ledger; order states, recovery, reconciliation and adjustment events; account binding and filtering; kill switch with clearing and single-order cancel; recompute before submit |
| First live run | IBKR precautionary settings, with the Gateway's "bypass order precautions for API orders" setting off and recorded in configuration; dividend reinvestment off in the program's account; a written manual cancel procedure; recheck of Nautilus 2.0 status and IB issues; the program's own account opened as a margin account (O3, D16) and funded; capital size decided (section 8.3) |
| Strategy research | The research loader and its cutoff test (section 2); the backtest wrapper and its acceptance check (D7) |
| Automatic live run | Change records and staged rollout; an override procedure; the automatic approval rule |

## 7. MVP done criteria

1. **Paper.** One buy and one sell, each approved and closed by a later run. One submit-unknown drill and one kill-switch drill with clearing (sections 4.1 and 4.4). A shorter moving average or a manual target may force the sell.
2. **Live.** After step 1 and the "first live run" tier. At least one buy, approved, submitted by the program, read back and reconciled. If the rule says cash at go-live, the owner sets a small manual target at or above the minimum trade size (O7). The next regular run sells it, which also tests a live sell. This buy can be the small live order that the cutoff test in section 9 needs.

After both pass, D14's rule is replaced by researched strategies.

## 8. Deferred and open items

### 8.1 Before automatic live trading

- The automatic approval rule, and how the owner is reached when a batch falls outside it.
- Scheduling, notifications and remote approval.
- The last tier of section 6.

### 8.2 Review questions (all decided 2026-12-08)

| ID | Decision | Main alternatives considered |
|---|---|---|
| O1 | Submit after approval and disconnect; the MVP uses MOO (section 4, D5) | Stay connected with the owner present before the session; separate approve and submit steps; MOC, LOO, LOC; a day order (kept as D5's fallback) |
| O2 | Translate auction orders in the backtest wrapper, built for strategy research and checked against prototype results (D7) | Share only the target function and compute fills outside Nautilus (common for daily strategies, first fallback); wait for upstream support; another framework |
| O3 | The program trades in its own IBKR account | Same account with an instrument list and a capital cap; same account with the owner avoiding the program's instruments |
| O4 | Automatic yfinance cross-check every run; unreachable only warns (section 4.6) | Manual check; another free source; no outside source |
| O5 | The lock covers research only, enforced by the loader (section 2) | The rule without a loader; asking before every run |
| O6 | A missed rebalance is skipped | Run late on the missed signal; re-evaluate on the latest close |
| O7 | A manual target with limits for the live buy when the rule says cash (sections 4.2 and 7) | Wait for the signal to turn |

### 8.3 Other open decisions for the owner

- **Maximum drawdown.** Fix the measure first. In our data, daily drawdowns are 1.5 to 4.4 pp deeper than month-end ones (a, `research/prototypes/decision-drawdowns/`). QQQ's figure depends on whether 2000 to 2002 is included.
- **Capital size.** Needed before the first live run. It sets the per-order cap and the buy size. Whole-share rounding error grows with price divided by capital, and options need 100 shares per contract.
- **Option level.** The IBKR option permission level, needed before the options phase. The account type is decided (D16).

### 8.4 Extending the design

Built in now, to avoid a later migration:
- `strategy_id` on targets. The order formula nets strategies into one order per instrument, so a `strategy_id` on fills could not record who got which shares (a, 2026-12-08). A second strategy therefore brings an allocation table (fill, strategy, quantity); the MVP's fills backfill it with one row each.
- Instruments by IB contract id. Each fill keeps its own contract id and a link to its order, because combo orders fill per leg (Nautilus `execution/spreads.rs`; b).
- Order type, time in force and limit price per order.
- Adjustment events as a general type with a source (owner or IB record) and an evidence reference, so option assignments and expiries can later be recorded from IB's records.

Decided later:
- **Sells and buys in one batch.** If a sell does not fill and the buys do, the margin account borrows up to the value of the buys. D16 covers price gaps only. To be decided before a strategy sells and buys in one batch; the MVP never does.
- **Several strategies in one account:** the allocation rule, and two strategies that want different fill timings for one instrument. Nautilus lets only one strategy claim an instrument's external orders in a netting account (`docs/concepts/execution/reconciliation.md`; b).
- **Options:** limit orders with repricing, combo orders (Nautilus issues #5619, #5620), assignments and expiries, and a separate data source for option prices and unadjusted ETF prices with cash dividends. Research notes 02, 06, 09, 13 and 16.
- **Schwab:** Nautilus has no Schwab adapter (research note 19), so Schwab needs a new decision under D2 and D3.

## 9. Tests on the owner's account

These need a brokerage login, which only the owner does. On the paper account the agent runs them once the owner has logged in (owner, 2026-12-12); anything on the live account the owner runs.

| Test | Affects | Before |
|---|---|---|
| MOO orders sent after the previous close, including on a weekend, survive the API disconnect, the Gateway's restart and a logout | D5 | First paper run |
| A fill at least four days old is read through the Flex query, matched by Order Reference or IB order id; the report's period and generation attributes; how Flex shows a corrected trade; whether a fill has the same execution id, time and price in the API and in Flex; whether the Flex service accepts a date range per request | Recovery | First paper run |
| The paper account's Flex carries Order Reference | Recovery on paper | First paper run |
| The paper account accepts and fills MOO orders. If not, the owner decides what paper runs use, and MOO is first tested by the small live order | Paper runs | First paper run |
| The node gets a price for MOO orders from the free or delayed feed | Section 4.5 | First paper run |
| How long IB lists completed orders; node startup with ETF positions across Gateway restarts; a submit after a gap longer than that (error 103; Nautilus #5277, #5428, #5598) | Sections 4.1 and 4.5 | First paper run |
| With the bypass setting off, an order beyond the precautionary settings is rejected or held `Inactive`, and appears in ib_async's raw open-order list | Sections 4.1 and 4.2 | First paper run |
| The kill-switch tool cancels with the same client id after the node exits, after a Gateway restart and after a new login | Section 4.4 | First paper run |
| When the evaluation day's bar is final, and what a download before the next open returns | Earliest run time; section 4.6 | First paper run |
| The trading hours IB reports for an ETF around a holiday and an early close, and how many days ahead they reach | The calendar check (section 4.6) | First paper run |
| The date `ADJUSTED_LAST` is anchored to, how both series change on a later download with and without a dividend in between, on which day a dividend's step appears, and how many decimals each series has | Snapshots; the data checks (section 4.6) | First paper run |
| The free market-data feed is enough for daily history; the paper login needs 2FA or not | Data subscription; paper operation | First paper run |
| MOO submit and cancel cutoffs. Paper accounts do not run real auctions, so this needs IBKR support or a small live order (research note 18) | The cutoff (4.3); kill switch limits | Refined after the first live order |
| A second account under the same login, and which paper account belongs to it | O3; account filtering | First live run |
| An IBKR Mobile login with the Gateway's username disturbs the Gateway | Manual cancel | First live run |
| An open auction order across a split; the same tests for MOC, LOO and LOC | Section 4.2; D9 | When first needed |
| Earliest SPY daily bar; 30 years in one request | Backtest depth; download pacing | Strategy research |

### 9.1 How the paper tests run

This is the design for `tests/paper_tests/`, written before they are built. The owner decided on 2026-12-11 that these scripts live in the repository and write their output to a git-ignored directory; AGENTS.md adds that they are never run in CI, carry no account information and read ids and keys only from the environment or git-ignored local configuration. The rest below is not confirmed by the owner. It was reviewed once before being written down (c, design review of 2026-12-11).

- **Who runs them.** The owner logs IB Gateway in to the paper account; the agent never types the password. The agent then runs the commands, order stages included (owner, 2026-12-12; before that the owner ran them, 2026-12-11). The code is unchanged: an order stage still asks its question and still refuses without a terminal. The agent therefore runs an order stage in a pseudo-terminal, reads the question, and answers yes only when it is word for word one of the expected questions (`place` has a second one when the account already holds SPY), with the paper account's last four characters and the expected action; otherwise it answers no. That helper is not in the repository; whether to build the agent's answer into the commands is not decided.
- **Scripts, not pytest tests (owner, 2026-12-11).** Each paper test is a command, `python -m tests.paper_tests.<name> <stage>`, that runs one named stage and exits. pytest never collects them, so CI cannot run them and no switch has to stay unset; they are still under the quality gate. A test that passes by leaving an order resting, and procedures that need the owner between steps, fit a command better than a test function.
- **Connection.** Host, port, client id and account id come from `QT_IB_HOST`, `QT_IB_PORT`, `QT_IB_CLIENT_ID` and `QT_IB_ACCOUNT`; the Flex token and query id from `QT_FLEX_TOKEN` and `QT_FLEX_QUERY_ID`. They are read from the environment or a git-ignored `.env`, never from the command line, which the shell would remember. Nothing has a default except the host. A script refuses to run when `CI` is set.
- **Paper only.** Before any other request a script checks all of the following, and stops on the first that fails:
  - the account id given has the form of a paper id: `DU`, at most one capital letter, then digits (owner, 2026-12-12: the form with a letter was added after a first run met a paper id that has one; that IB issues no other form is not documented either). That every such id is a paper account and no live id has this form is not documented by IBKR (c); it is the weakest of these checks;
  - the Gateway manages exactly that one account;
  - the port is not 4001 or 7496, the usual live ports;
  - the account type IB reports is not a live one, if the first run shows that IB reports it.

  The connection asks for nothing at startup; the managed accounts arrive with the handshake and are checked before the first request, which is the one for the account type. For the read-only stages the owner turns on the Gateway's own Read-Only API setting: ib_async's `readonly` flag only leaves out its own order requests at startup and stops no order (`ib.py`; b). A stage that places or cancels an order also shows that the account is the paper one, with the last four characters of its id, and goes on only when the answer is yes; the owner chose this over typing the id (2026-12-11). The answer comes from the owner or, on the paper account, from the agent (**Who runs them**). It sets the account on every order and never runs without that question.
- **Orders.** The first order stage sends one share of SPY at the open, tagged with an order reference that starts with `qt-paper-`. If the paper account does not accept or fill it, the order stages stop there and the owner decides what paper runs use (the fourth row of the table). The stage that tests the precautionary settings needs an order beyond a limit: the owner lowers the paper Gateway's size limit to one share and the stage sends two, so that no large order is ever written (owner, 2026-12-11).
- **Cleanup.** Every order stage starts by listing the open orders and positions the scripts left, and goes on only after whoever runs it has cancelled them or confirmed that they belong to the stage. Shares a stage bought are recorded in its stage file; only those are ever sold, and without the file nothing is sold: the owner closes the position by hand or resets the paper account.
- **Stages.** Some rows of the table need the owner to act between two steps: disconnect, restart the Gateway, log out, or wait days for the Flex query. Each step is one stage; a stage keeps what the next one needs in a file under the output directory and tells the owner what to do next.
- **Output.** Each stage writes one JSON file to `paper_results/` at the repository's root, wherever it is run from; git ignores that directory. A file is built from a list of allowed fields, not by scrubbing: it holds what the table asks (a count, a yes or no, a status, a time, a number of decimals), never an account id, an order, perm or execution id, a quantity, a cash amount, an address or a token. The scripts print the same and nothing else, and do not turn on ib_async's own logging, which prints whole records. The one exception is the question before an order stage, which shows the last four characters of the account id on the screen and writes them nowhere. When the owner runs a command, the owner tells the agent the outcome in words; files, tracebacks and screenshots are not shared (owner, 2026-12-11). When the agent runs it, the agent sees the output and those four characters; they stay out of commits, pull requests and CI logs. Either way only the conclusion goes into this section.
- **Order of work.** Read-only stages first: the connection, the account check and whether the login needed a second factor; both daily series for SPY with their decimals, their last bar and its time of download, and their anchor, repeated on a later day and across a dividend; the trading hours IB reports around a holiday and an early close; whether the free feed gives daily history. Then the order stages: a market-on-open order is accepted, also on a weekend; it survives the disconnect, the restart and the logout; its fill is read back through the API, and how long IB lists the completed order; the Flex query, if the paper account has one: Order Reference, the report's period and generation attributes, the execution id, time and price against the API's, a date range per request; an order beyond the precautionary setting is held or rejected and shows in the raw open-order list; a cancel with the same client id works after a restart and after a new login. The rows that need the Nautilus node come with the node, and the rows due after the first paper run are outside this section.
- **Built so far.** The three read-only commands: `connection check`, `history daily` and `hours show`. How to run them is in the README. They answer how many decimals each series has, whether the two series have the same days and end today, whether `ADJUSTED_LAST` equals `TRADES` on the last bar, how many dividend steps and falls the ratio shows, and what hours IB reports. They do not show on which day a step appears, and nothing can observe whether the login asked for a second factor; the owner notes that. None of them has run against a Gateway yet. The first order command is `moo`, with the stages `place`, `check`, `cancel` and `sell`: one share of SPY at the next open, whether it is still listed after a disconnect, a restart or a logout, taking it back, and selling it again if it filled. Its stage file holds the buy's reference, whether its share was bought, and the reference of a sell. The rules, chosen so that these commands hold at most one share and never sell short even when IB stops listing a finished order: `place` refuses while an order of these commands is open or a stage is on record, and its question says when the account already holds SPY; a buy that IB shows filled is recorded as a bought share; `sell` needs that record, no sell on record, no open order of these commands and at least one share of SPY in the account; a sell leaves the record only when IB shows it cancelled, and the whole stage ends when IB shows the sell filled, or shows it nowhere while the account holds no SPY; `cancel` forgets a stage only when no order of these commands is open and either IB shows the buy cancelled and no share was bought, or the account holds no SPY; `check` never forgets a buy it cannot see. A stage that these rules cannot end, and a stage file that cannot be read, are ended by the owner, who looks at the account and deletes the file. A question is asked only where both the keyboard and the screen are a terminal. Not covered: an open order that IB does not list; the owner trading SPY by hand in the paper account while a stage is on record, which the commands cannot tell from their own share; a short position in SPY. `reads all` runs every read of the program's broker (section 4.8) and reports which worked and how many records each returned; it has not run against a Gateway yet. Readings that only a Gateway can confirm (c): how long a completed order is listed; that the open-order list can be read with the Gateway's Read-Only API on; that IB's notice 399 on an accepted order shows as status `ValidationError`, so whether the order is listed open is what tells acceptance.

## 10. Known and accepted risks

- **Survivorship bias.** IB has no delisted ETFs ([R3]).
- **Adjusted prices are approximate.** Nautilus backtests book no dividends, and reproducibility depends on kept snapshots. Deriving dividends from the `ADJUSTED_LAST` to `TRADES` ratio is an inference (c).
- **Pre-lock price levels in later snapshots.** They carry later dividends and splits (a, synthetic test, 2026-12-08). Returns are unaffected, so research uses returns, not levels.
- **A pre-release framework places live orders** (Nautilus 2.x; D3, D4).
- **The program can trade the live account.** Approval, the recompute and IBKR's precautionary settings limit the loss from a program error.
- **Nothing watches resting orders.** The kill switch cannot act after auction cutoffs or while IB Gateway is logged out (section 4.4).
- **Framework switch cost is unproven.** D2 confines Nautilus to submission, but no documented case shows a cheap switch (c).

## 11. Verification

Each layer passes before the next starts. Layers 1 to 3 need no brokerage login. GitHub Actions runs them on every pull request.

| Layer | Covers | How | Run by |
|---|---|---|---|
| 1. Unit tests | The order formula, pre-trade checks, signal, calendar, ledger states, the recovery table, fill merging, data checks, the run lock and approval expiry | Synthetic data and hand-written IB records | Automated |
| 2. Simulated end-to-end | A whole rebalance, steps a to h, started from the command line as a real process | A simulated IB stands in for ib_async and for the Nautilus node, behind the two interfaces our code uses to read IB and to submit orders. It keeps positions, orders, fills and cash in a file, so its state outlives the run's process. Scenarios end the run at chosen points and start it again | Automated |
| 3. Replay of IB records | Parsing and recovery against IB's real formats | In the repository, records written by hand in the format seen on the paper account, with invented values. Real records stay on the owner's machine in a git-ignored folder, and the tests that replay them run only there (owner, 2026-12-11) | Automated for the hand-written records; the owner for the real ones |
| 4. Account tests | The assumptions marked (c) | Section 9, on the paper account | The agent or the owner, after the owner logs in |
| 5. Paper run | The whole pipeline with IB Gateway and Nautilus | Section 7, step 1 | Owner |
| 6. First live order | Behaviour on the live account | Section 7, step 2 | Owner |

- **Layer 2 scenarios.** A buy and a sell, each closed by a later run. The crash drill of section 4.1 and the kill-switch drill of section 4.4. A passed cutoff, a recompute difference, a partial fill, an expired order, a corrected fill and a reconciliation difference.
- **Rules checked in every scenario.** No order is sent twice. No order is sent without a valid approval. No sale exceeds the position. No sent batch is left unable to close. The ledger agrees with the simulated IB.
- **Limit.** The simulated IB encodes our reading of IB's behaviour. Layer 2 therefore tests our code and not ib_async, the Nautilus node or IB Gateway. When a layer 3 or layer 4 result contradicts the simulation, the simulation is corrected first.

## Sources

Local clones: NautilusTrader develop at c09af0c (and v2.0.0rc10 where noted); ib_async at 3c2bfa4. Accessed 2026-12-07 and 2026-12-08. Paths without a repository name are in the Nautilus IB adapter (`crates/adapters/interactive_brokers/src/`) or in ib_async (`ib_async/`).

- [R1] Nautilus `data/convert.rs` lines 246 to 256 (`price_type_to_ib_what_to_show`).
- [R2] IBKR TWS API, Historical Bar Data: https://interactivebrokers.github.io/tws-api/historical_bars.html (accessed 2026-12-07).
- [R3] IBKR TWS API, Historical Data Limitations: https://interactivebrokers.github.io/tws-api/historical_limitations.html (accessed 2026-12-07).
- [R4] Nautilus `execution/commands.rs` line 182 (`orderRef` from `client_order_id`); `execution/parse.rs` lines 490 to 499 (text after the last `:` dropped); `common/enums/order.rs` lines 336 and 475 (MOC read back as market, AUC as DAY).
- [R5] Nautilus `crates/execution/src/matching_engine/mod.rs` lines 4435 to 4476 (at-the-open and at-the-close rejected, also in rc10); `docs/concepts/backtesting/bar-execution.md` lines 112 to 152 (no next-bar-open fill mode).
- [R6] Nautilus `docs/concepts/execution/policies.md` lines 258 to 271 and 291; `execution/updates.rs` line 1141 and lines 1826 to 1846 (`Inactive` to `OrderRejected` or `OrderCanceled`); `crates/model/src/events/order/rejected.rs` (no venue error code).
- [R7] Nautilus `execution/core.rs` lines 3079 to 3110 and `docs/integrations/interactive_brokers.md` lines 30 to 40 and 249 to 257 (own client id only; one client id per process; completed orders listed for a limited time).
- [R8] Nautilus `crates/risk/src/engine/mod.rs` lines 585 (`bypass`), 1622 to 1660 (market order price) and 2336 to 2375 (denied without a price).
- [R9] Nautilus `crates/model/src/enums.rs` lines 2039 to 2056; `crates/persistence/src/backend/parquet/catalog/write.rs` lines 155 to 164 and 255 to 264.
- Research notes 01 to 20, with their own sources, and the experiment scripts and results under `research/prototypes/`. Both are kept outside this repository.
