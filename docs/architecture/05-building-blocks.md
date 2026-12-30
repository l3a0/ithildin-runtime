# Architecture, section 5: Building blocks

This page is section 5 of [the architecture](00-README.md), in the order of the arc42 template. It answers which modules and workers make up the platform, the types they pass, and which may import which.

## Contents

- [The loop and its adapters](#the-loop-and-its-adapters)
  - [Six things differ by mode](#six-things-differ-by-mode)
  - [No module asks which mode it is in](#no-module-asks-which-mode-it-is-in)
  - [One simulator serves backtest and shadow](#one-simulator-serves-backtest-and-shadow)
  - [What a worker works through](#what-a-worker-works-through)
- [Types and interfaces](#types-and-interfaces)
  - [The data the workers pass](#the-data-the-workers-pass)
  - [The interfaces](#the-interfaces)
  - [Eleven choices for a reviewer to check](#eleven-choices-for-a-reviewer-to-check)
- [Package layout and the import rule](#package-layout-and-the-import-rule)
  - [Which module may import which](#which-module-may-import-which)
  - [How tests hold the rule](#how-tests-hold-the-rule)
  - [What the rule costs](#what-the-rule-costs)

## The loop and its adapters

[design.md](../design.md#one-runtime)'s `## One runtime` says backtest, paper and
live run the same modules and differ only in adapters at the edges. The usual
name for that shape is ports and adapters. A port is an interface the modules
define, and an adapter is one implementation of it that talks to the outside
world. No module imports an adapter.

Each component runs as its own process,
processes pass everything through files, and the platform is an
event pipeline. [design.md](../design.md#processes-and-files)'s
`## Processes and files` gives the reasoning and the rules. So each module
here runs as one worker, a process of its own that the host keeps running.

The supervisor writes the run's plan, whose event reaches every worker, and
each one listens on its own queue. An event there wakes the worker for a blob
it reads, such as one of these.

- An input's decision result.
- The plan.
- The run's halt or stop.
- The kill switch.

Once woken, the worker takes four steps in order.

1. It checks the keys it builds from the plan.
2. It reads the output files that the input's decision result lists.
3. It writes its own output files.
4. It writes its own decision result last.

A worker's entry point builds the
adapters for the mode it is given and hands them to the module, so the module
never learns which mode it is in.

The figure below is a C4 container diagram.

```mermaid
flowchart TB
    sup["Supervisor<br/>writes the plan, sets deadlines,<br/>keeps no state of its own"]
    plan[("plan<br/>lists the run's decisions")]
    sup --> plan

    subgraph workers["Workers, one process per module, identical in every mode"]
        direction TB
        data["Data"]
        exec_recover["Execution, first<br/>settles orders in doubt, reads positions,<br/>open orders, cash, the broker's records<br/>and fills, then reconciles"]
        alpha["Alpha model<br/>Bollinger band"]
        risk["Risk model"]
        cost["Cost model"]
        pc["Portfolio construction<br/>equal risk weight"]
        exec_send["Execution, then<br/>runs the order manager, risk gate,<br/>journal and order path"]
        mon_report["Monitoring, last<br/>pages what the stages stored,<br/>pings the heartbeat"]
    end

    snap[("snapshot")]
    acct[("account<br/>book and broker account")]
    book[("reconciled book,<br/>the hard caps as read<br/>and the session's valuation")]
    fc[("forecast and the<br/>signals behind it")]
    cons[("constraints")]
    sched[("cost schedule")]
    target[("target portfolio and<br/>how it was sized")]
    outcome[("send outcome")]

    plan --> data
    plan --> exec_recover
    snap --> exec_recover
    data --> snap
    exec_recover --> acct
    exec_recover --> book
    snap --> alpha --> fc
    snap --> risk
    book --> risk --> cons
    snap --> cost --> sched
    snap --> pc
    fc --> pc
    cons --> pc
    sched --> pc
    book --> pc --> target
    target --> exec_send
    cons --> exec_send
    snap --> exec_send
    exec_send --> outcome --> mon_report

    subgraph adapters["Adapters, which each worker's entry point builds"]
        lakesrc["Two read-only buckets<br/>marketlake's lake and its live segments,<br/>in S3 or in two folders"]
        clock["History clock or wall clock"]
        timer["Timer<br/>reads wall time and a monotonic clock, and tests fake it"]
        broker["Simulated or paper broker"]
        store["Blob store<br/>S3, or a memory-backed folder"]
        alertsink["Alerts and heartbeat"]
        queue["Queue<br/>SQS, or a named pipe fed by the memory-backed folder"]
    end

    lakesrc -. "Bucket, the lake read through data's mirror" .-> data
    clock -. "Clock" .-> data
    timer -. "Timer, for deadlines" .-> sup
    timer -. "Timer, for deadlines" .-> mon_report
    timer -. "Timer, for deadlines" .-> exec_recover
    timer -. "Timer, for deadlines" .-> exec_send
    timer -. "Timer, for a late forecast" .-> pc
    clock -. "Clock, for the cutoff" .-> exec_send
    clock -. "Clock, for the simulator" .-> broker
    broker -. "Broker" .-> exec_recover
    broker -. "Broker" .-> exec_send
    store -. "BlobStore" .-> workers
    alertsink -. "Alerts" .-> mon_report
        queue -. "Queue, the store's change events" .-> workers
```

Each cylinder is one component's output files for a decision, and the decision
result that lists them, each a blob written once at a key fixed by the run,
the stage and the decision. A solid arrow into a worker is an output it
reads.

A decision result reaches the workers that read it in three steps.

1. A worker writes its decision result.
2. S3's event for that result reaches the queue of each worker that reads it.
3. The event wakes that worker's receive loop, and the loop hands the work to a free handler in the worker's pool.

Every
worker reads the plan, which the diagram draws only into the two that start
the day, and monitoring reads every component's results but the read after the close, the daily report and the comparison with a replay of the same day, which the diagram
leaves out to stay legible. Each dotted arrow from an adapter is a port,
labelled with its name, and each mode is one choice of adapter for each port. It draws no arrow from recover to alpha, which only a strategy that [reads its holdings](#a-model-may-read-its-own-strategys-holdings) needs. The diagram leaves out two kinds of port read to stay legible: each worker's heartbeat, and the `Clock` read that stamps a record's own time, such as a journal entry's `built_at`, which every writer makes.
Execution appears twice, for two of its three stages, each in one
process, and each stage writes its own decision result. Execution recovers first and then, once the target portfolio
exists, sends. Execution's recover stage reconciles the book with the broker, and monitoring pages what the decision's stages stored and pings last. Execution has a third stage the diagram leaves out, the read after the close, `execution/close`. It reads the send stage's result, reads the broker only at a session's last decision once the close has passed, and the supervisor waits for its result before it stores the run's stop. Monitoring has a stage the diagram leaves out too, the daily report, `monitoring/report`, the one stage that reads the close's files. At a session's last decision it writes the session's report from them, a halted read included. It also reads every journal entry from its own key, compares each of the journal's checkpoints with them, and pages a checkpoint that is wrong and an entry the journal lost or changed, as [How the daily report checks each checkpoint](08-crosscutting-concepts.md#how-the-daily-report-checks-each-checkpoint) says. A third stage of monitoring's, `monitoring/replay`, reads the send stage's result and its inputs' at a session's last decision, and records the session's comparison with a replay of the same day. The stage counts a decision whose send stage met a halted input as a match with no orders on either side. It runs every other decision's stages again on what the run recorded, as [How a decision is replayed](06-runtime.md#how-a-decision-is-replayed) says, so a difference it finds is most often one in code.

Two groups of workers run at the same time.

1. Execution's recovery for a decision waits for data's snapshot and for its
   own send result and read after the close for the decision before, so it reads the broker at the
   decision's own time, and reconciles the book with the broker itself, halting on a difference. A monitoring stage that repeats the check is [#11](https://github.com/l3a0/ithildin-runtime/issues/11)'s and not built yet.
2. Alpha and cost need only the snapshot, apart from the alpha stage of a
   strategy that [reads its holdings](#a-model-may-read-its-own-strategys-holdings), which also waits for
   recover once [#993](https://github.com/l3a0/ithildin-runtime/issues/993) builds it. Risk also needs the reconciled
   book, the hard caps as recover read them and the session's valuation, so the
   three models overlap. Portfolio construction reads those three files and the
   snapshot too.

Execution sends only what the target portfolio asks for, so nothing it sends
can come from a snapshot or a book that is not stored yet. When it sends, it
checks each order against the book it replays from the journal at that
moment, not against a blob.

**Table:** What each mode plugs in at each edge

| Mode | Data source | Clock | Broker, and when it fills | Blob store and journal | Alerts and heartbeat |
| --- | --- | --- | --- | --- | --- |
| Backtest | A folder holding marketlake's lake and the folder of segments beside it, the bars and quotes a test names | History clock | Simulated, by order type: a market-on-close order at its session's official close, and the day's market order at once, a buy at the decision's ask and a sale at its bid | A memory-backed folder, holding the backtest's own journal, gone when it ends, in the test environment or on a developer's machine | Recorded, not sent |
| Shadow | marketlake's S3 bucket, captured bars and the day's quotes, plus the imported download until capture covers the lookback. A drill's blob, `runs/shadow/<run>/drills/move.json`, can add one move flag beside one quote's midpoint at one decision, and changes no price | Wall clock | Simulated, by order type, the same rule as the backtest. A market-on-close order stays open until a stored snapshot holds the official close, which the data source holds from the 18:30 sweep, so the run's read of the day's fills finds it open, which counts as read. The evening step after the sweep stores a snapshot that holds the close and fills the order that evening, as [After the sweep, on shadow](06-runtime.md#after-the-sweep-on-shadow) says. A close missing at that step's last try, or at the next recover stage, halts under hard limit 3, that missing input means stop, not flatten: at the stale lag of 0 a strategy's file writes, data reads the instrument as stale and its result holds the halt. The order keeps working, and the next recover stage fills it once the close is stored | The shadow environment's bucket, with the shadow journal | Sent |
| Paper | marketlake's S3 bucket, captured bars and the day's quotes, plus the imported download until capture covers the lookback | Wall clock | Paper broker, at its own simulated fill, which for a market-on-close order is the quote near the close rather than the auction price | The paper environment's bucket, with the paper journal | Sent |
| Live | marketlake's S3 bucket, captured bars, read under [the record of splits](../team-charter.md#5-release), and the day's quotes, plus the imported download until capture covers the lookback | Wall clock | Live broker, at its own fill | The live environment's bucket, with the live journal | Sent |

Every mode reads bars through one `DataSource`, which sits inside `data` and calls the same marketlake reader over the same mirror. The modes differ in
which bucket the mirror reads, which bars that bucket holds and which clock drives them, not in how they read. Shadow alone also reads its run's move drill blob, through a wrapper in `runtime/data_worker.py` rather than a branch in `data`, and it can add one flag and changes no price. A lookback that holds the imported download beside captured bars [halts](../design.md#a-lookback-that-crosses-a-change-of-series), unless the download is Schwab's, adjusted to the session capture began on. For GLD and USO an exploratory comparison with a second vendor shows the two on one scale there, and nothing measures it for another instrument. Shadow
reads live bars and decides real orders, but fills them in the simulated
broker, so no order reaches any broker. The diagram leaves out the
live broker, because only the owner switches to it.

### Six things differ by mode

Modes differ in six things, and they fall into two groups.

The figure below is a C4 component diagram.

```mermaid
flowchart LR
    subgraph sees["What a strategy sees"]
        direction TB
        data["Data source's bucket"] ~~~ clock["Clock"] ~~~ broker["Broker"]
    end
    modules["The same modules<br/>in every mode"]
    subgraph goes["Where records and signals go"]
        direction TB
        blob[("Blob store,<br/>with the journal")] ~~~ queue["Queue"] ~~~ alert["Alert channel"]
    end
    sees <--> modules
    modules --> goes
```

[design.md](../design.md#one-runtime) names the three adapters that change what a
strategy sees:

1. The data source's two buckets, folders in a backtest and two prefixes of marketlake's S3 bucket otherwise.
2. The clock. Whether a run measures it, as [The time servers](03-context-and-scope.md#the-time-servers) says, goes with it.
3. The broker.

It lists three more beside them, which change only where records and signals go:

1. The blob store, which holds the journal too.
2. The queue.
3. The alert channel.

Those three differ because a backtest of 1,461 decisions must not append to the
paper journal or page the owner.

### No module asks which mode it is in

A module that asks has broken the shape, because its backtest would then test a
branch the paper run never takes.

The broker adapter also decides which account a worker acts for. A worker's
lease, a blob that names the one instance allowed to change that account while it holds the lease, and
its kill switch both belong to that account. So a backtest's simulated account
never shares the paper account's lease.

### One simulator serves backtest and shadow

1. **It fills by the order, not by the mode.** The order's type and time in
   force decide the fill, and [What fills, and when](#what-fills-and-when) gives
   the rule.
2. **Its state outlives a run.** It keeps the account as a log, one blob for each
   call that changed it, written before the call returns, outside any run's
   prefix, as [The simulated broker's account](08-crosscutting-concepts.md#the-simulated-brokers-account) says.
3. **Its prices are what data stored.** `StoredPrices` reads one decision's
   result and snapshot through `core.Storage`, with the checks every stage
   makes of them, and `execution.brokers` imports `core` alone, so marketlake's
   reader never loads there.
4. **It can fail on purpose.** A test hands it `Faults`, a value that names what
   happens to an order, a read or the account. One fills one leg of a pair in
   part, or not at all, so a replay runs the stranded-leg path paper trading
   will. A fault changes an order as it enters, or what the account does, and
   none holds randomness. The account's own checks answer a repeated id, a wrong
   type and zero shares, and `reject` gives a fixed rejection. On shadow a drill
   hands it four faults alone, through the run's faults blob. One is a cancel
   whose confirmation is lost, ending at a UTC time no later than its order's
   cancel cutoff, as
   [Drill the late cancel under a pulled switch](../what-a-person-runs.md#drill-the-late-cancel-under-a-pulled-switch)
   says. Another rests one decision's orders unfilled, as
   [Drill the day order's window on shadow](../what-a-person-runs.md#drill-the-day-orders-window-on-shadow)
   says. The third fails every read of the broker's fills until a UTC time, as
   [Drill the sync thread's alarm on shadow](../what-a-person-runs.md#drill-the-sync-threads-alarm-on-shadow)
   says. The fourth loses one order's request, as
   [Drill an order given up as lost on shadow](../what-a-person-runs.md#drill-an-order-given-up-as-lost-on-shadow)
   says.
5. **It is reached as any broker is.** `OrderPath` alone submits to it, in `src/`
   and in the tests, through a relay where a test needs the clock to move first,
   as [a sweep of the source](#which-calls-reach-the-broker) holds. So each order
   meets the gate and the journal first.

#### What fills, and when

1. **A market-on-close order at `cls`** rests when it comes at or before its
   session's close by the clock, and is rejected after it. Its session is the one
   of the decision that sent it.
2. **It fills whole at that session's official close**, at the first call after
   the close by the clock that reads a price and whose decision's snapshot holds
   that session's bar.
   Until then it is working, and it can be cancelled while the clock reads no
   later than the close, as item 9 says. Nothing here ends an order whose bar never comes, and
   data halts only while that session is in the lookback.
3. **The fill says what price it was given.** Its `at` is the session's close, its
   `received_at` is the clock's, and the log names the stored snapshot that
   gave the price. Its `basis` is `signal_close` where the decision that sent it
   had read a close of that session, and `official_close` otherwise. So a result
   that fills at a close its signal read is told by its own fills. The price
   itself is the settling snapshot's, which a revision can have moved. A market
   order's fill, under item 5, has the `basis` `quote`.
4. **Cash and shares move exactly**, as the journal's book moves them, with no
   rounding. A sale can open a short.
5. **A market order for the day fills whole at once**, in the call that takes
   it, a buy at the ask and a sale at the bid of the quote in the snapshot of
   the decision that sent it. `core.quote_faults` judges that quote at the
   decision's time, so a backtest's fills do not move with its clock. Before the
   close the gate has already judged it at its own time. At the close itself a
   decision reads no quote, and the gate halts on a market order for the day
   whose instrument has none, so the order never reaches the broker. A
   backtest's clock reads the decision's own time, so a market order decided at
   the close halts that decision. Its `at` and `received_at` are the
   clock's, its `basis` is `quote`, and the log names the decision's stored
   snapshot, which holds the quote's stamps and the row as received. A snapshot
   with no quote of the instrument, and a quote with a fault, are each a
   rejection that names why, cut short where it would be long, so the answer
   stays inside the journal's raw limit. Under the faults `reject_later` and `fill_none` it
   rests instead, and one still working at its close expires unfilled. One on
   its way is judged as it arrives. It is not taken when it arrives past its
   close, under another decision's prices, or with a quote that is missing or
   has a fault, and otherwise it fills. A read of the orders reads no price, so
   it leaves one of its own decision that arrives before its close on its way,
   as item 9 says. Any other order is rejected.
6. **A client order id of an order it took, or has or had on its way, is refused** with
   an answer that says so, which the order path reads as in doubt.
7. **It moves only forward.** A call whose clock reads before the log's newest
   call, or before the decision its prices are of, halts, apart from those of
   item 9.
8. **A price it needs and cannot read halts the call**, apart from those of item
   9. An order past its close needs one, and so does an order it takes. A result
   or a snapshot that is missing, stale or of another decision gives none.
9. **No clock and no price stops a cancel, or a read of the orders.** Neither reads
   a price, and both leave a close that needs one, and a market order on its way
   that needs its quote, to the next call that reads one.
   A cancel is judged by the clock it reads, or by the log's newest call where the
   clock gives no UTC time. `open_orders`, `orders`, `lookup` and `find_order`,
   which say what there is to cancel, give the log as it stands where the clock
   would halt them, dated by the later of the clock and the log's newest call. The price is that a clock that
   went back can cancel an order whose close had passed and was not yet settled.
   What stops these calls is the log: one that cannot be read or written, a number
   lost 101 times, and a clock that gives no UTC time on an account that holds no
   call but its opening. A test's fault can stop a read of the orders, and stops no
   cancel.

#### What a simulated fill leaves out

A result that quotes one of these fills as evidence names what it leaves out, as
[A backtest names what it could not have traded](../design.md#a-backtest-names-what-it-could-not-have-traded-and-each-model-states-how-it-fails)
asks.

1. **The scale.** A fill at a close is at the bar's close on the bar's own scale, which
   `basis` does not state. The USO prices imported from Yahoo, 2012-04-10 to
   2020-04-28, are eight times those that traded
   ([A lookback that crosses a change of series](../design.md#a-lookback-that-crosses-a-change-of-series)).
2. **The auction.** `official_close` never means the closing auction's print. The
   bar the fill was priced from states its `venues`, and a consolidated close is
   the last trade on any of them.
3. **The cutoffs.** A live order or cancel past the broker's or the exchange's
   cutoff is refused, and this account takes both up to the close. `basis` says
   nothing of that. The order's `submitted_at` does.
4. **Size.** A fill is whole whatever its size, and moves no price.
5. **Terms it does not book.** Commission, borrow, interest, distributions, credit
   on a short's proceeds and buying power read as unknown, never as zero. A split
   is [#191](https://github.com/l3a0/ithildin-runtime/issues/191)'s, and the broker makes no trade of its own, such as a forced close or a
   buy-in.
6. **The time a market order lands.** A market order fills at the decision's
   quote whatever the time of the call, so its cost from the decision's midpoint
   is half the spread by construction and never shows the market moving in
   between. `OrderPath` abandons a send past the moment its quote stops being
   readable, which bounds how late a fill can come, apart from an order a test's
   `Late` fault holds on its way.
7. **An order on its way across decisions.** A market order on its way that
   arrives under another decision's prices is not taken, where a real broker
   fills an order whenever it lands. So a test of an order in doubt on this
   simulator never meets one that fills in a later decision after a lookup found
   nothing, which is the case where sending it again would double it. Within one
   decision a read of the orders can find nothing while a market order waits on
   its way, and the next call that reads a price takes it or misses it, as item 5
   of `#### What fills, and when` says.
8. **The quote's kind.** The bid and the ask are what the quote-kind contract in
   `data/quote_kinds.csv` says of them. On shadow and paper they read as the best
   bid and ask, though the source types each answer as NBBO, the national best bid
   and offer across every US exchange, or NFL, which it calls a non-fee-liable
   quote, and marketlake's columns do not say which, as `## Decisions` of
   [2026-11-26](../design.md#2026-11-26) records.

The figure below is a C4 dynamic diagram.

```mermaid
sequenceDiagram
    participant R1 as Shadow run 1
    participant S as Simulated broker
    participant B as The account's log
    participant R2 as Shadow run 2, new VM
    R1->>S: submits an order that rests
    S->>B: reads the log forward
    S->>B: stores a call that holds the order
    S-->>R1: answers that it is accepted
    Note over R1: The run ends
    R2->>S: reads the fills, under a decision whose snapshot holds the close
    S->>B: reads every call the log holds
    S->>B: stores a call that holds the fill
    S-->>R2: answers with the fill
```

### What a worker works through

The event that design.md says modules are written against is one decision
result. In a backtest each worker works through every decision of the span in
turn. In the other modes it works through one trading day's decisions, as
design.md's `### A worker works through a span of decisions` says.

## Types and interfaces

A class diagram shows the types the workers pass to each other, each written
as an output file that a decision result lists, and the interfaces each module implements. Two diagrams follow, one
for the data the workers pass and one for the interfaces.

Three kinds of arrow appear.

1. A plain arrow means one type refers to the other.
2. A hollow diamond means the type holds one it was given.
3. A dotted arrow means the type returns or uses the other.

### The data the workers pass

The figure below is a C4 code diagram.

```mermaid
classDiagram
    direction LR

    class Instrument {
        +InstrumentId id
        +str symbol
    }
    class Bar {
        +InstrumentId instrument
        +date session
        +Decimal open
        +Decimal high
        +Decimal low
        +Decimal close
        +int or None volume
        +str basis
        +str origin
        +str vintage_id
        +datetime end
        +str interval
        +datetime first_seen
        +str or None fetched
        +datetime or None fetched_at
        +str or None fetched_end
        +datetime or None fetched_end_at
        +datetime knowable_at
        +str or None source
        +date or None source_as_of
        +str price_kind
        +str venues
        +str delay
        +str volume_counted
        +list excess_places
    }
    class Snapshot {
        +datetime decision_at
        +dict bars
        +dict quotes
        +dict status
        +bool provisional
        +dict flags
        +list segments
        +list partitions
        +dict ledgers
        +dict rows
        +list faults
        +datetime or None quotes_read_at
        +ClockReading clock
        +SplitsRead splits
        +require_fresh(needed)
    }
    class SplitsRead {
        +str sha256
        +dict rows
        +dict covered_from
        +list pairs
    }
    class PairCover {
        +InstrumentId instrument
        +date earlier
        +date later
        +SplitRow or None covered
        +str or None source
        +str or None partition
        +str or None partition_sha256
        +list close_prices
        +str close_kind
        +str or None fault
    }
    class SplitRow {
        +date added
        +str kind
        +InstrumentId instrument
        +date first_session
        +date or None last_session
        +int or None new_shares
        +int or None old_shares
        +datetime or None known_at
        +str read_from
        +int line
    }
    class ClockReading {
        +datetime read_at
        +list or None answers
    }
    class TimeAnswer {
        +str server
        +int or None offset_us
        +int or None error_us
        +int or None age_us
        +str or None received
        +str or None failed
    }
    class Segment {
        +str key
        +str version
        +str sha256
    }
    class SpikeFlag {
        +date session
        +str field
        +Decimal price
        +Decimal against
        +str rule
        +str note
    }
    class Quote {
        +InstrumentId instrument
        +Decimal or None bid
        +Decimal or None ask
        +Decimal or None last
        +int or None volume
        +datetime or None bid_at
        +datetime or None ask_at
        +datetime or None last_at
        +datetime or None fetched_at
        +datetime captured_at
        +bool or None realtime
        +str or None status
        +str price_kind
        +str last_kind
        +str venues
        +str volume_counted
        +str normal_status
        +int or None max_age
        +Decimal or None max_spread_share
        +dict received
        +list excess_places
    }
    class Basket {
        +dict legs
    }
    class Forecast {
        +str strategy
        +Basket basket
        +int direction
        +int horizon_sessions
        +Decimal confidence
    }
    class Signal {
        +str name
        +Decimal value
        +date first_session
        +date last_session
    }
    class ForecastSet {
        +list forecasts
        +list signals
    }
    class Constraints {
        +str strategy
        +dict max_order_qty
        +dict max_position
        +Decimal max_gross
        +int max_open_orders
        +Decimal max_net
        +Decimal loss_stop
        +int moc_cutoff
    }
    class HardCaps {
        +dict max_order_qty
        +dict max_position
        +Decimal max_gross
        +int max_open_orders
        +Decimal loss_stop
        +int moc_cutoff
        +Decimal share
        +Decimal stress_move
        +Decimal stress_low
        +Decimal stress_high
        +str stress_vintage
        +date stress_through
        +int stress_max_age_days
        +Decimal share_step
    }
    class TargetPortfolio {
        +datetime decision_at
        +str strategy
        +dict shares
    }
    class Sizing {
        +str strategy
        +dict wanted
        +list cut
    }
    class Book {
        +dict positions_by_strategy
        +dict open_orders_by_strategy
        +Decimal cash
        +int replayed_through
        +list in_doubt
        +list corrections
    }
    class Correction {
        +int seq
        +datetime at
        +bool repositions
    }
    class OrderIntent {
        +str client_order_id
        +str strategy
        +InstrumentId instrument
        +Decimal qty
        +OrderType type
        +TimeInForce time_in_force
    }
    class OrderType {
        <<enumeration>>
        MARKET
        MARKET_ON_CLOSE
    }
    class TimeInForce {
        <<enumeration>>
        DAY
        CLS
    }
    class OrderState {
        <<enumeration>>
        INTENDED
        APPROVED
        REFUSED
        ABANDONED
        SENDING
        IN_DOUBT
        ACKNOWLEDGED
        PARTLY_FILLED
        FILLED
        REJECTED
        EXPIRED
        LOST
        CANCEL_SENT
        CANCELLED
    }
    class OrderRecord {
        +OrderIntent intent
        +int decision
        +OrderState state
        +str or None broker_order_id
        +Decimal filled
        +list entries
        +datetime or None sent_at
        +datetime or None cancel_at
        +datetime or None acked_at
    }
    class OrderEntry {
        +int seq
        +str kind
    }
    class Fill {
        +str fill_id
        +str or None correction_id
        +str broker_order_id
        +str or None client_order_id
        +InstrumentId instrument
        +Decimal qty
        +Decimal price
        +str at_text
        +datetime at
        +datetime received_at
        +list excess_places
        +FillBasis or None basis
    }
    class FillBasis {
        <<enumeration>>
        SIGNAL_CLOSE
        OFFICIAL_CLOSE
        QUOTE
    }
    class Ack {
        +Outcome outcome
        +str or None broker_order_id
        +BrokerOrder or None order
        +bytes raw
        +datetime received_at
    }
    class Outcome {
        <<enumeration>>
        ACCEPTED
        REJECTED
        NOT_SENT
        MAY_HOLD
        UNKNOWN
        NOT_FOUND
        SEVERAL
    }
    class BrokerOrder {
        +str broker_order_id
        +str or None client_order_id
        +InstrumentId instrument
        +Decimal qty
        +Decimal filled
        +OrderType or None type
        +TimeInForce or None time_in_force
        +BrokerState state
        +datetime submitted_at
    }
    class BrokerState {
        <<enumeration>>
        WORKING
        PENDING_CANCEL
        FILLED
        CANCELLED
        EXPIRED
        REJECTED
        UNKNOWN
    }
    class FoundOrder {
        +Outcome answer
        +list rows
        +bool whole_list
        +bytes raw
    }
    class OrderLookup {
        +str client_order_id
        +datetime or None since
        +datetime asked_at
        +FoundOrder or None found
        +Ack or None answer
    }
    class PositionsRead {
        +dict positions
        +list received
        +bool whole
    }
    class OrdersRead {
        +list orders
        +list received
        +bool whole
    }
    class FillsRead {
        +list fills
        +list received
        +bool whole
    }
    class CashRead {
        +Decimal cash
        +list received
        +bool whole
    }
    class RecordsRead {
        +list records
        +list received
        +bool whole
    }
    class BrokerRecord {
        +str record_id
        +RecordKind kind
        +Decimal amount
        +str or None instrument
        +datetime at
        +datetime received_at
        +list excess_places
    }
    class RecordKind {
        <<enumeration>>
        FEE
        INTEREST
        DIVIDEND
        DEPOSIT
        WITHDRAWAL
        OTHER
    }
    class ReceivedPage {
        +bytes body
        +datetime at
    }
    class JournalAck {
        +int seq
        +str entry_hash
    }
    class Verdict {
        +bool approved
        +Limit or None limit
        +Decimal or None value
        +Decimal or None bound
        +str or None missing_term
        +bool adding
        +Decimal or None worst_loss
        +Decimal stress_move
        +LossReading loss
        +list past
    }
    class Limit {
        <<enumeration>>
        MAX_ORDER_QTY
        MAX_POSITION
        MAX_GROSS
        MAX_OPEN_ORDERS
        MAX_NET
        LOSS_STOP
        MOC_CUTOFF
        STOP
        CLOSE_ENTRY
        IN_DOUBT
        POSITION
        SPLIT
    }
    class PastLimit {
        +Limit limit
        +Decimal value
        +Decimal bound
    }
    class LossReading {
        +Decimal loss
        +Decimal bound
        +bool past
        +date session
    }
    class CostSchedule {
        +dict terms
        +estimate(instrument, qty, price, kind) Decimal
    }
    class CostTerm {
        +CostKind kind
        +CostSide side
        +Decimal fixed
        +Decimal per_share
        +Decimal per_dollar
        +str source
    }
    class CostKind {
        <<enumeration>>
        CHARGE
        GAP
    }
    class CostSide {
        <<enumeration>>
        BOTH
        SELL
    }
    class AccountRead {
        +PositionsRead positions
        +OrdersRead open_orders
        +CashRead cash
        +datetime since
        +RecordsRead records
        +FillsRead fills
    }
    class Valuation {
        +date session
        +Decimal value
        +Decimal cash
        +dict positions
        +dict marks
        +int replayed_through
    }
    class GateInputs {
        +HardCaps caps
        +Valuation or None valuation
        +StopState stop
        +PlannedClose or None close_entry
        +str or None stress_of
        +Book or None loss_book
    }
    class PlannedClose {
        +str strategy
        +list~OrderIntent~ orders
    }
    class StopState {
        <<enumeration>>
        ABSENT
        FIRED
        UNREADABLE
    }
    class SendOutcome {
        +datetime decision_at
        +list~SentOrder~ orders
        +list~StrategySent~ strategies
        +list~Remainder~ remainders
    }
    class SentOrder {
        +str client_order_id
        +OrderState state
    }
    class StrategySent {
        +str strategy
        +StrategyEnd end
        +str reason
    }
    class StrategyEnd {
        <<enumeration>>
        SENT
        NO_ORDER_NEEDED
        PARTLY_SENT
        OFF
    }
    class Remainder {
        +str strategy
        +InstrumentId instrument
        +Decimal qty
    }
    class BlobRef {
        +str key
        +str sha256
    }
    class StoredBlob {
        +BlobRef ref
        +str etag
        +datetime stored_at
    }
    class BlobHeader {
        +int format
        +str deployment
        +str run
        +str stage
        +str kind
        +datetime decision_at
        +dict inputs
        +str release
        +dict config_hashes
    }
    class DecisionResult {
        +BlobHeader header
        +list outputs
        +HaltRecord halt
    }
    class HaltRecord {
        +str reason
        +BlobRef cause
        +list restart_records
        +list found_outputs
        +list unstored
    }
    class RestartRecord {
        +int format
        +str worker
        +int restart_count
        +int exit_status
        +str signal
        +str error_tail
    }
    class Heartbeat {
        +int format
        +str writer
        +datetime at
    }
    class Lease {
        +int format
        +str vm
        +str boot
        +str container
        +int restart_count
        +str handler
        +str release
        +str run
        +datetime taken
        +datetime expires
        +str status
        +int count
        +bool owed
        +str owed_from
        +datetime owed_expired
    }
    class Plan {
        +int format
        +str deployment
        +str run
        +str mode
        +str release
        +list decisions
        +list pings
    }
    class BundlePlan {
        +str bundle
    }
    class JournalEntry {
        +int seq
        +int format
        +datetime built_at
        +dict body
        +str prev_hash
        +hash() str
    }
    class Halt {
        +str reason
    }

    Plan <|-- BundlePlan
    Snapshot o-- Bar
    Snapshot o-- Quote
    Snapshot o-- Segment
    Snapshot o-- SpikeFlag
    Snapshot o-- ClockReading
    Snapshot o-- SplitsRead
    SplitsRead o-- SplitRow
    SplitsRead o-- PairCover
    PairCover --> SplitRow
    ClockReading o-- TimeAnswer
    Bar --> Instrument
    Quote --> Instrument
    Forecast --> Basket
    ForecastSet o-- Forecast
    ForecastSet o-- Signal
    TargetPortfolio --> Instrument
    Sizing --> Instrument
    Sizing --> Limit
    OrderIntent --> Instrument
    Book o-- OrderIntent
    Book o-- Correction
    OrderRecord o-- OrderIntent
    OrderRecord o-- OrderEntry
    OrderRecord --> OrderState
    Fill --> Instrument
    Fill --> FillBasis
    BrokerOrder --> Instrument
    BrokerOrder --> OrderType
    BrokerOrder --> TimeInForce
    BrokerOrder --> BrokerState
    Ack o-- BrokerOrder
    Ack --> Outcome
    PositionsRead o-- ReceivedPage
    OrdersRead o-- ReceivedPage
    OrdersRead o-- BrokerOrder
    FillsRead o-- ReceivedPage
    FillsRead o-- Fill
    CashRead o-- ReceivedPage
    RecordsRead o-- ReceivedPage
    RecordsRead o-- BrokerRecord
    BrokerRecord --> RecordKind
    StoredBlob o-- BlobRef
    DecisionResult o-- BlobHeader
    DecisionResult o-- HaltRecord
    HaltRecord o-- BlobRef
    HaltRecord o-- RestartRecord
    FoundOrder o-- BrokerOrder
    FoundOrder --> Outcome
    OrderLookup o-- FoundOrder
    OrderLookup o-- Ack
    CostSchedule o-- CostTerm
    CostTerm --> CostKind
    CostTerm --> CostSide
    OrderIntent --> OrderType
    OrderIntent --> TimeInForce
    Verdict --> Limit
    Verdict o-- LossReading
    Verdict o-- PastLimit
    PastLimit --> Limit
    GateInputs o-- HardCaps
    GateInputs o-- Valuation
    GateInputs --> StopState
    SendOutcome o-- SentOrder
    SendOutcome o-- StrategySent
    SendOutcome o-- Remainder
    StrategySent --> StrategyEnd
    GateInputs o-- PlannedClose
    PlannedClose o-- OrderIntent
```

#### The records a journal entry's body holds

`journal/entries.py` holds one frozen dataclass for each kind of entry, and [What a journal entry's body holds](08-crosscutting-concepts.md#what-a-journal-entrys-body-holds-and-how-a-retry-is-recognised) says what each one records. The figure below is a C4 code diagram.

```mermaid
classDiagram
    direction LR

    class OpeningEntry {
        +str account
        +Decimal cash
    }
    class ReadEntry {
        +str stage
        +datetime decision_at
        +BlobRef ref
        +datetime at
    }
    class DecisionEntry {
        +str deployment
        +str run
        +datetime decision_at
        +list targets
        +list orders
        +list off
        +dict inputs
        +int read
        +int synced
    }
    class CloseEntry {
        +str deployment
        +str run
        +datetime decision_at
        +str strategy
        +int fill
        +list orders
        +dict inputs
        +int read
        +int synced
    }
    class IntentEntry {
        +int decision
        +OrderIntent order
    }
    class VerdictEntry {
        +str client_order_id
        +Verdict verdict
        +datetime now
        +StopState stop
        +int or None close_entry
        +int book
        +bytes caps
        +str caps_sha256
        +BlobRef snapshot
        +BlobRef constraints
        +BlobRef valuation
    }
    class AbandonedEntry {
        +str client_order_id
        +str reason
    }
    class SendingEntry {
        +str client_order_id
    }
    class AckEntry {
        +str client_order_id
        +str broker_order_id
        +bytes raw
        +bool cut
        +datetime received_at
    }
    class RejectedEntry {
        +str client_order_id
        +str reason
        +bytes raw
        +bool cut
        +datetime received_at
    }
    class InDoubtEntry {
        +str client_order_id
        +str reason
        +bytes or None raw
        +bool cut
        +datetime received_at
    }
    class LostEntry {
        +str client_order_id
        +int read
        +str reason
    }
    class FillEntry {
        +Fill fill
        +int read
    }
    class DisputedFillEntry {
        +Fill fill
        +int read
    }
    class ExpiredEntry {
        +str client_order_id
        +Decimal filled
        +bytes raw
        +bool cut
        +datetime received_at
    }

    DecisionEntry ..> ReadEntry : read names its number
    CloseEntry ..> ReadEntry : read names its number
    IntentEntry ..> DecisionEntry : decision names its number
    IntentEntry ..> CloseEntry : decision names its number
    VerdictEntry ..> CloseEntry : close_entry names its number
    FillEntry ..> ReadEntry : read names its number
    DisputedFillEntry ..> ReadEntry : read names its number
    LostEntry ..> ReadEntry : read names its number
```

### The interfaces

The interfaces are Python `Protocol` classes. A `Protocol` names the methods a
type must have, and any class with those methods satisfies it without
inheriting from it. That is what lets a run swap the simulated broker for the
paper one without either knowing about the other.

`Progress` is the `report` the receive loop hands each handler. The handler
calls it to say it is not hung, and a clock's wait hears a stop through it, as
[How a component learns of a change](../design.md#how-a-component-learns-of-a-change)
says.

The figure below is a C4 code diagram.

```mermaid
classDiagram
    direction LR

    class DataSource {
        <<Protocol>>
        +snapshot(decision_at) Snapshot
    }
    class Clock {
        <<Protocol>>
        +now() datetime
        +monotonic() float
        +reading() ClockReading
        +wait_until(datetime, Progress)
    }
    class Progress {
        <<Protocol>>
        +\_\_call\_\_()
        +wait_for_stop(timeout) bool
    }
    class Bucket {
        <<Protocol>>
        +list(prefix) list
        +read(key, version) BucketObject
    }
    class BucketObject {
        +str key
        +bytes data
        +str or None version
        +str or None sha256
    }
    class Host {
        <<Protocol>>
        +meminfo() str
        +stat() str
    }
    class Timer {
        <<Protocol>>
        +now() datetime
        +monotonic() float
        +after(seconds) object
    }
    class Queue {
        <<Protocol>>
        +receive(limit) list
        +done(Event)
        +extend(Event)
        +release(Event)
    }
    class Event {
        +str bucket
        +str key
        +EventKind kind
        +str or None etag
        +str or None sequencer
        +str handle
    }
    class Route {
        +str reader
        +EventKind kind
        +str key
        +str name
        +matches(EventKind, key) bool
    }
    class Broker {
        <<Protocol>>
        +str alias
        +submit(OrderIntent) Ack
        +find_order(OrderIntent, since, mapped) FoundOrder
        +orders(since) OrdersRead
        +lookup(broker_order_id) Ack
        +fills(since) FillsRead
        +positions() PositionsRead
        +open_orders() OrdersRead
        +account() CashRead
        +activities(since) RecordsRead
        +cancel(broker_order_id) Ack
        +clock() ClockRead
    }
    class AlphaModel {
        <<Protocol>>
        +forecast(Snapshot) ForecastSet
    }
    class RiskModel {
        <<Protocol>>
        +constraints(Book, Snapshot, HardCaps, Valuation) Constraints
    }
    class CostModel {
        <<Protocol>>
        +schedule(Snapshot) CostSchedule
    }
    class RiskGate {
        <<Protocol>>
        +check(OrderIntent, Book, Snapshot, Constraints, GateInputs, now) Verdict
        +loss(Book, Snapshot, Constraints, GateInputs, now) LossReading
    }
    class BlobStore {
        <<Protocol>>
        +create(key, data, sha256) str
        +get(key) bytes
        +head(key) StoredBlob
        +list(prefix, after) list
        +replace_if_match(key, data, sha256, etag) str
        +delete_if_match(key, etag)
        +announce(key)
    }
    class Storage {
        -BlobStore store
        -Alerts alerts
        +put(StageKind, key, data, attempt) Stored
        +put_result(key, DecisionResult) DecisionResult
        +exists(key) bool
        +keep(key, data) BlobRef
        +read_blob(key) bytes
        +find_blob(key) bytes or None
        +read_result(key, decision_at) DecisionResult
        +read_output(result_key, DecisionResult, BlobRef, decision_at, entry, of_a_halt) OutputFile
        +announce(key) bool
        +retry_held() list
        +unstored() list
        +halt_record(Halt) HaltRecord
    }
    class StageKind {
        <<enumeration>>
        DETERMINISTIC
        CAPTURING
    }
    class OutputFile {
        +BlobHeader header
        +list entries
        +bool trade_nothing
    }
    class Alerts {
        <<Protocol>>
        +alarm(Alarm)
        +heartbeat()
    }
    class Journal {
        -BlobStore store
        -str account
        -str writer
        +view(through) View
        +record(View, record, at) JournalAck and View
        +replay() Book
        +in_doubt() list
        +head() JournalAck or None
        +read(after) Iterator~JournalEntry~
        -build(body, built_at, on) JournalEntry
        -append(entry) JournalAck
    }
    class View {
        +str account
        +JournalAck through
        +datetime or None opened_at
        +datetime or None sent_at
        +dict orders
        +dict live
        +dict decisions
        +dict decided
        +dict closes
        +dict reads
        +dict fills
        +list disputes
        +dict records
        +list unmatched
        +dict outside_fills
        +Book book
        +repeats(Fill) Repeat
        +record_repeats(BrokerRecord) Repeat
        +unmatched_repeats(kind, name, held) Repeat
        +unowned(Fill) str or None
        +acknowledged(broker_order_id) OrderRecord or None
        +closing(strategy) int or None
    }
    class Account {
        -Journal journal
        -RiskGate gate
        -Controls controls
        +str alias
        +path(Broker, report) OrderPath
        +view(report) View
        +record(View, record, report) View
        +alarm(Alarm, report) str
        +settle(report)
        +unstored() list
    }
    class Controls {
        -BlobStore store
        +stopping(where, tries, with_stop, clears, closing) Stopping or None
    }
    class OrderPath {
        -Broker broker
        +send(client_order_id) OrderState
        +hold(client_order_ids) list
        +abandon(client_order_id, reason) OrderState
        +loss(deployment, run, decision_at) list
        +positions() PositionsRead
        +open_orders() OrdersRead
        +account() CashRead
        +activities(since) RecordsRead
        +fills(since) FillsRead
        +lookup(broker_order_id) Ack
        -submit(JournalAck) answer
    }
    class Monitoring {
        -Alerts alerts
        +alarm(Alarm)
        +report(run)
    }
    class core {
        <<module>>
        +reconcile(Book, orders, AccountRead) tuple
    }

    Journal o-- BlobStore
    Storage o-- BlobStore
    Storage o-- Alerts
    Monitoring o-- Alerts
    Account o-- Journal
    Account o-- RiskGate
    Account o-- Controls
    Account ..> OrderPath
    Controls o-- BlobStore
    OrderPath o-- Broker
    OrderPath ..> OrderState
    DataSource ..> Snapshot
    Clock ..> Progress
    Clock ..> ClockReading
    Bucket ..> BucketObject
    AlphaModel ..> ForecastSet
    RiskModel ..> Constraints
    CostModel ..> CostSchedule
    RiskGate ..> Verdict
    RiskGate ..> LossReading
    Broker ..> Ack
    Broker ..> FoundOrder
    Broker ..> PositionsRead
    Broker ..> OrdersRead
    Broker ..> FillsRead
    Broker ..> CashRead
    Broker ..> RecordsRead
    Journal ..> View
    Journal ..> JournalAck
    View ..> Book
    View ..> OrderRecord
    OrderPath ..> core
    Monitoring ..> core
```

### Eleven choices for a reviewer to check

The two diagrams above, and the one in the second item, make eleven choices for a reviewer to check. Several are proposals for the issue that owns the piece, and each says so where it is one.

1. [A forecast is about a basket, not an instrument](#a-forecast-is-about-a-basket-not-an-instrument).
2. [A model may read its own strategy's holdings](#a-model-may-read-its-own-strategys-holdings).
3. [A bar carries where it came from](#a-bar-carries-where-it-came-from).
4. [`Snapshot.require_fresh()` is how a module refuses a gap](#snapshotrequire_fresh-is-how-a-module-refuses-a-gap).
5. [Only `OrderPath` holds a `Broker`](#only-orderpath-holds-a-broker).
6. [The risk gate holds no state of its own](#the-risk-gate-holds-no-state-of-its-own).
7. [The risk model writes each decision's limits](#the-risk-model-writes-each-decisions-limits).
8. [The book comes from the journal](#the-book-comes-from-the-journal).
9. [The cost model writes a schedule rather than answering calls](#the-cost-model-writes-a-schedule-rather-than-answering-calls).
10. [How a target is sized](#how-a-target-is-sized).
11. [Every type that crosses between workers has a file form](#every-type-that-crosses-between-workers-has-a-file-form).

#### A forecast is about a basket, not an instrument

The Bollinger strategy forecasts a spread, which is two legs in a fixed ratio for the day. A `Basket` holds `{USO: 1, GLD: −h}`, so one forecast carries the whole position and portfolio construction never has to know it is a pair. A leg is a number of shares per unit of the basket, never an amount of dollars, so a model that weighs its legs in dollars divides each weight by the price it decided on.

**Table:** What each field of a forecast says

| Field | What it says |
| --- | --- |
| `basket` | Both legs, `{USO: 1, GLD: −h}`, whatever the direction. A flat forecast names them too, so a target built from it writes each leg as zero rather than leaving it out |
| `direction` | The unit, +1 to hold the basket long, −1 to hold it short and 0 to hold none. A flat position is direction 0, never a missing forecast |
| `horizon_sessions` | 1 for this strategy, because it remakes the forecast at each decision |
| `confidence` | 1 for this strategy, because its rule grades no strength |

##### What the model returns and its stage stores

The model returns a `ForecastSet`, its forecasts and the signals behind them, because both come from one calculation. A `Signal` is one value the model fitted, with the first and last session whose prices it read. The six this strategy writes are the hedge ratio, the spread, the spread's mean and standard deviation, the z-score and the unit. The types refuse a basket with no leg, a forecast out of its bounds, and a set with no forecast, no signal or two signals of one name.

Each strategy's alpha stage stores the forecasts in `forecast.json` and the signals in `signals.json`. Any halt the handler meets becomes the stage's result, whose header names each result and file it had read and storage had accepted, so the halt says what it was judged from.

#### A model may read its own strategy's holdings

Prices alone do not settle what every rule holds. Two runs with the same prices can hold positions bought at different ones, and only the fills say which. So a strategy may ask for its own **holdings**: what it holds, what it paid, and its orders still working. [#993](https://github.com/l3a0/ithildin-runtime/issues/993) builds this, and until then every model reads the snapshot alone.

A strategy whose position the prices settle does not ask. Its model works the position out again at every decision, as [How the model knows which unit it holds](01-introduction-and-goals.md#how-the-model-knows-which-unit-it-holds) says, and what it wants never depends on what filled.

##### How holdings reach a model

1. The strategy's file sets `reads_holdings = true` in its `[alpha]` section. The stage table then gives that strategy's alpha stage a second input, execution's recover stage, whose row comes before every model's.
2. Recover brings the journal up to date and compares its book with the broker, as at every decision, and stores `book.json`.
3. Recover takes each asking strategy's quantities and working orders from that stored book. One function in `core` adds the entry price and the opening time, from the strategy's fills up to the last journal entry the book was replayed through.
4. Recover halts where the shares those fills add up to differ from the book's. Otherwise it stores one record, `holdings.json`, which maps each asking strategy to its holdings. Where no strategy asks, it stores no such file.
5. The strategy's alpha stage reads its own part and hands it to the model beside the snapshot. The forecast's header names the file by its key and SHA-256.

The figure below is a C4 code diagram, of what such a model is handed. A model that does not ask keeps `forecast(Snapshot)`.

```mermaid
classDiagram
    class HoldingsModel {
        <<Protocol>>
        +forecast(Snapshot, Holdings) ForecastSet
    }
    class Holdings {
        +str strategy
        +dict legs
        +list working
    }
    class HeldLeg {
        +Decimal qty
        +Decimal entry_price
        +datetime opened_at
    }
    class WorkingOrder {
        +InstrumentId instrument
        +Decimal unfilled_qty
    }
    HoldingsModel ..> Holdings
    HoldingsModel ..> ForecastSet
    Holdings o-- HeldLeg
    Holdings o-- WorkingOrder
```

**Table:** What each field in the figure says

| Field | What it says |
| --- | --- |
| `strategy` | The strategy the holdings are of |
| `legs` | A `HeldLeg` for each instrument the strategy holds. A flat strategy has none |
| `qty` | The shares held, negative for a short |
| `entry_price` | The average price of the shares held, as [How the entry price is worked out](#how-the-entry-price-is-worked-out) says |
| `opened_at` | The broker's time of the fill that took the instrument from zero, or across it, so a rule can tell how long it has held |
| `working` | A `WorkingOrder` for each order of the strategy that has not ended, so a model can tell a flat strategy from one whose first order is still working |
| `unfilled_qty` | What may still fill, negative for a sale |

Holdings carry no cash, no other strategy's rows, and no order or broker id.

A forecast still states the whole position the strategy wants, never the change. Execution subtracts what is held and what is working, so a model that wants a working order to stand forecasts the same position again. A direction of 0 asks for flat. Where the model asks for flat, or the size comes out different, while an order still works, execution halts the decision until [#272](https://github.com/l3a0/ithildin-runtime/issues/272) can cancel and replace one.

##### How the entry price is worked out

1. It counts fills in the order they moved the journal's book, never by the broker's time. A trade a person confirms late counts at its confirmation.
2. A fill that adds moves the average, and one that reduces leaves it. A fill that crosses zero starts again at its own price and time.
3. It takes the price each fill records, before fees and dividends. A simulated order at the close fills at the close itself, which a live order may not get, so a result quoted from such fills says so.
4. The average is kept exact and rounded once, half to even, to the places a price declares, as it is stored.

A leg is one instrument, so its bounds are not those of a position as [a result counts it](../design.md#a-backtest-is-judged-against-its-position-bias-and-a-significance-test-is-built-where-its-null-holds), from flat to flat across every leg. A fill that crosses zero starts a new entry price here and ends no position there.

A split also has to restate the entry price, which [#191](https://github.com/l3a0/ithildin-runtime/issues/191) owns. Until then a split halts the decision, except the three kinds that [read as a move of the market](06-runtime.md#what-each-difference-leads-to). A model that reads its entry price sees one of those as a gain or a loss. A correction that moves shares with no fill has no price, and [#227](https://github.com/l3a0/ithildin-runtime/issues/227) decides what it gives.

##### Why the model reads neither the journal nor the book

**Table:** What each source gives a model

| Question | `holdings.json` | `book.json` | The journal |
| --- | --- | --- | --- |
| Does it say what was paid? | Yes | No. It holds shares and cash, and no price | Yes |
| Do the forecast, the limits and the size start from one book? | Yes | Yes | Not always. The journal can grow between two reads |
| Can a replay repeat the forecast? | Yes. The replay runs recover on the journal as it stood at the decision, then the model | Yes | Only if each forecast also stores how far it read |
| Who decides what a partial fill means? | One function, for every strategy | One fold, for every strategy | Each model's own code |
| What can a model see? | Its own strategy's holdings | The whole account | The whole account, with order ids |

A price added to `book.json` would change the stored book of every run, asking or not.

Alpha's role gains no permission, because it already reads what a run stores. Alpha's queue does need one more event rule, for recover's result. Every environment on AWS that runs a deployment holds that rule, whether or not a strategy there asks, before a release relies on it.

##### What halts a model that reads holdings

1. A halt of recover is passed on, so the strategy makes no forecast at that decision.
2. A `holdings.json` that is missing, cannot be read or leaves the strategy out halts the strategy's stage. None of these reads as flat, because a model told it holds nothing would forecast from a position it does not have.
3. Where a strategy's file does not ask, its alpha stage halts as it builds a model whose `forecast` takes anything but the snapshot, an optional argument included. So no model can take missing holdings for flat ones.
4. No forecast is made from holdings that an order in doubt may have changed. Recover halts today on one it cannot settle, and [#877](https://github.com/l3a0/ithildin-runtime/issues/877) owns what a later decision does beside one.

A decision that never ran leaves no gap in the holdings, because the next recover works them out from the whole journal. It can still leave a gap in what the strategy did. A price that crossed a threshold only at the missed decision is not acted on.

##### What limits a rule that reads its entry price

Nothing new bounds such a rule.

- The caps on size bound what it holds.
- The daily loss stop refuses new orders once the account's loss passes it. It sells nothing, and it refuses the rule's own exit too until a person clears it, so a held position can go on losing.
- The retiring check halts a strategy whose registered sample has fallen too far.

Three things follow for whoever writes the rule.

1. **The gate does not yet count a loss the rule itself fixes.** Its worst loss reads the stress move alone. So a strategy whose rule fixes a larger loss is not to be put on any account, shadow included, until [#33](https://github.com/l3a0/ithildin-runtime/issues/33) builds that. No code refuses one, so the review of its file has to.
2. **An average moves as a position grows.** A loss measured from the average is larger, measured from the first fill, once the strategy has added at worse prices. Its registration states the loss with additions counted.
3. **A flat strategy does not know it has just left.** Holdings are empty after an exit, so a rule whose entry still holds would enter again at the next decision. The strategy's rule says what prevents that.

##### What reading holdings costs

Reading holdings costs six things.

1. The forecast starts only after recover ends, where today the two run side by side. The risk model already waits for recover, so a decision grows by at most the time the model takes. In a backtest, such a model can no longer run ahead of the decisions before it.
2. A decision recover halts has no stored forecast for the strategy, where today the forecast is stored and only the order is lost.
3. Any fill whose price, size or time differs can change later forecasts, even when every order fills whole. So paper and a backtest can part and stay apart, and a person comparing them starts at the first order that differs.
4. The strategy's [decision path](../design.md#a-strategy-is-judged-over-a-sample-and-runs-unchanged-through-it), the code whose change closes its sample, also covers the function that adds the entry price and the arithmetic it uses.
5. Research on the strategy keeps its own fills and hands them to that function, where a price-only model needs closes alone.
6. A decision scored by replay, as after a switch-off, has to read the holdings the strategy would have had by its own trades, not what the account did meanwhile. [#919](https://github.com/l3a0/ithildin-runtime/issues/919) builds that scoring and says what it starts from.

#### A bar carries where it came from

##### What each field of a bar says

**Table:** The fields that say where a bar came from and when it closed

| Field | What it says |
| --- | --- |
| `origin` | Whether marketlake captured the bar or imported it |
| `vintage_id` | The vintage the bar was read from |
| `first_seen` | When the platform first held the bar |
| `basis` | Which price the series carries, such as `raw` for as traded or `adjusted` for numbers its source had already adjusted, where the word does not say for what |
| `end` | When the bar closed |
| `interval` | How long the bar is |
| `knowable_at` | The earliest the platform could have held the bar, as the rules below say |
| `fetched`, `fetched_at`, `fetched_end`, `fetched_end_at` | marketlake's `fetch_ts` and `fetch_end_ts` as received, each beside its UTC instant, and `None` where marketlake holds none |
| `source`, `source_as_of` | An imported row's source and the date that source recorded its values, and `None` on a captured row. With `basis` they are the bar's series, as `core.series_of` reads it, and a lookback that holds two series of one instrument [halts the decision](../design.md#a-lookback-that-crosses-a-change-of-series), but for the one change from Schwab's import to captured bars, which an exploratory comparison shows on one scale for GLD and USO alone |
| `volume` | The volume, or `None` where marketlake holds none, as on both Chan vintages |
| `excess_places` | The names of the prices received with more places than `Price` declares, each kept unrounded |

A bar also names each price's kind, the venues it covers and any delay from its source, and its volume how it was counted, in `price_kind`, `venues`, `delay` and `volume_counted`, with a field no source states recorded as `unstated` unless an owner's ruling that the contract's `read_from` names states it, as the rule that [a recorded price states what kind of price it is](../design.md#a-fill-is-measured-from-the-decision-and-a-position-depends-on-a-market-it-does-not-control) requires. A reader takes a field that holds no word as `unstated` too. The data module copies the four fields into each bar from its price-kind contract, `data/price_kinds.csv`, a tracked file that is dated and only ever added to, so a later row never changes what a recorded bar says. A needed bar of `unstated` kind halts the decision once its snapshot is stored. The rows for captured bars cover the sessions from 2026-09-08 to 2027-12-31. A decision whose newest captured bar is past the last row's last session halts, holding a shadow or paper account until a person clears it. A later row restarts decisions only where the session calendar also reaches past that day. [#940](https://github.com/l3a0/ithildin-runtime/issues/940) tracks a warning before either ends.

`vintage_id` and `first_seen` come from the data engineer's duty, in [the charter](../team-charter.md), to store when each value became available (*Inside the Black Box*, Kindle location L3884). `end` and `interval` let one daily bar and minute bars of the same instrument sit side by side, keyed in a snapshot by instrument and interval.

##### Which bars a snapshot returns

The data source applies one rule in every mode: `snapshot(decision_at)` returns only bars whose `end` and knowable time are both at or before the decision time. Four rules set those times.

1. A minute bar's `end` is marketlake's `bar_ts` plus its interval.
2. A daily bar's `end` is its session's close from the calendar.
3. A captured bar's knowable time is marketlake's `fetch_end_ts`, when the answer arrived, because that is the earliest the platform could have held it. A captured bar with none halts the decision, and so does a stamp with no stated zone. `fetch_ts`, when the request left, is kept beside it. A daily bar is fetched after its session's close, and one still in flight at a decision reads as not yet landed.
4. An imported bar's knowable time is its `end`, even where its row carries fetch stamps. A vintage records only `source_as_of`, the date its source recorded the whole series, which is 2012-04-10 for both Chan vintages, 2026-11-22 for GLD's and USO's Yahoo files and 2026-11-26 for SPY's and QQQ's. Read as the knowable time, it would leave no bar of a vintage recorded after its sessions knowable before any past decision, so a backtest over recorded history could never run. A backtest over imported rows states that assumption and names `source_as_of` as the date after which the vintage can carry corrections. USO's Yahoo prices before 2020-04-29 are eight times those that traded and its volume an eighth, as USO's row in `data/price_kinds.csv` states, on a factor in effect only from 2020-04-29. So a backtest there holds an eighth as many shares as the same dollars bought then. A per-share cost reads an eighth of what it was, a share cap binds late, and a share of the volume is unchanged. `adjusted` does not say the scale, because Chan's bars read `adjusted` too.

##### What a quote and a snapshot's flags carry

A `Quote` is one row of one capture, with what it was read under. `core.quote_faults` judges it, as [How a quote is judged](03-context-and-scope.md#how-a-quote-is-judged) says, and nothing in the record is judged.

**Table:** A quote's fields

| Field | What it holds |
| --- | --- |
| `bid`, `ask`, `last` | The price as received, or `None` where it was null, not finite or past the codec's digits |
| `volume` | The session's volume so far, or `None` where it was null or past the codec's integer |
| `bid_at`, `ask_at`, `last_at` | The UTC instant of Schwab's own stamp on each price, or `None` where the stamp is null or no instant |
| `fetched_at`, `captured_at` | When the request left and when the response landed, by the capture host's clock. The first is `None` where its stamp is null or no instant, and nothing reads it to decide |
| `realtime`, `status` | Schwab's flag and its security status, or `None` |
| `price_kind`, `last_kind`, `venues`, `volume_counted`, `normal_status` | Copied from the data module's quote-kind contract, `data/quote_kinds.csv`, a tracked file under the price-kind contract's rules. `price_kind` is the bid's and the ask's. Its rows, for Schwab's quotes as marketlake captures them, cover 2026-09-15 to 2027-12-31, and a quote of a session no row covers halts |
| `max_age`, `max_spread_share` | The maximum age in seconds and the maximum spread as a share of the midpoint that its strategies write, or `None` |
| `received` | Every column of the row by name, as text, a float as its shortest form and a null as `None` |
| `excess_places` | The names of the prices received with more places than `Price` declares, each kept unrounded |

A snapshot's quotes share one `captured_at`, and `Snapshot` refuses to be built with two. Six more of its fields say what its decision read of its quotes, from segments or from the sealed day.

1. `provisional` is true exactly when the decision read segments. A read of the sealed day is not provisional.
2. `segments` names each segment opened, by key, the bucket's version and the SHA-256 the bucket stored with it.
3. `partitions` names each sealed quotes partition linked, sorted, by the vintage id a bar's `vintage_id` uses.
4. `rows` holds every other row the cut 15 seconds before the decision kept, as text, whether or not the decision halts, because the gate can refuse a quote after the snapshot is stored. A row after the cut is in no snapshot, and marketlake's partition keeps it.
5. `faults` holds each reason the read of the quotes failed, in order.
6. `quotes_read_at` is the data worker's clock after the last answer of either read, and `None` exactly when the decision read no quote.

`Snapshot` refuses a provisional one that names a partition, one that names a segment and is not provisional, and one with no `quotes_read_at` that is provisional or names a partition.

`clock` is the reading of the machine's clock the decision was judged by, taken after the last answer the read waited on, as [The time servers](03-context-and-scope.md#the-time-servers) says. Its `answers` are `None` where nothing measured the clock, and otherwise hold two servers or more.

`splits` is what the decision read of the record of splits, `data/splits.csv`, which `data/splits.py` loads and judges each stored snapshot by: the SHA-256 of the file, or one over the file's and the added file's where a [strategy bundle](../design.md#where-a-strategy-comes-from) adds rows, every split row known by the decision for each instrument it reads, the first session of each instrument's earliest covered row, and, for each pair of sessions the checks read, the covered row that holds it or the quote that states the close of the session before, with a sealed day's key and SHA-256. A replay reads these and decides the same, whatever the file holds later. The design doc's rule that [a split reads as neither a gain nor a loss](../design.md#a-backtest-names-what-it-could-not-have-traded-and-each-model-states-how-it-fails) says what each halts. How many sealed days the read opened is in `Reading` and the read's log line, not here, because the run's cache answers a second read of one decision with none.

The data module's file format is 5. The codec refuses a record with a field it does not know or lacks, so a release on either side of this refuses the other's snapshot rather than misreading it.

A snapshot's `flags` map each flagged instrument to its `SpikeFlag` records, each holding the session, the price, the price it was judged against, the rule and a note, so monitoring's alert has a field to read. A bar's flag from the contradiction rule halts the decision once its snapshot is stored, a quote's adds no halt to the judge's, and a flag from the move rule or the below-the-low rule halts nothing. The price itself stays as received in its bar or its quote. A flag on a quote names the field `bid`, `ask` or `midpoint`.

#### `Snapshot.require_fresh()` is how a module refuses a gap

A snapshot is the set of bars and quotes one decision read, each bar pointing at the partition that holds it. A module calls `require_fresh(needed)` before reading, naming each instrument it needs and the intervals it reads of it, such as the daily bar. It raises `Halt` when any of them is absent from the snapshot or missing or stale. It also halts when any other instrument the snapshot holds is not fresh or holds no bar. So the default when something is absent is to stop, even when Data left an instrument or an interval out rather than marking it missing.

#### Only `OrderPath` holds a `Broker`

Every call to the broker goes through `OrderPath`.

##### Which calls reach the broker

`OrderPath` has one method per kind of call, and [the section on an order's path](#what-an-order-path-takes-and-what-it-answers) says what each takes.

- Sending an order, which is `send`.
- Asking the gate and journaling its answer with nothing sent, which is `hold`.
- Journaling that an order was never sent, which is `abandon`.
- Reading the day's loss with no order, which is `loss`.
- Reading the positions, the open orders, the cash, the broker's own records and the fills, and looking one order up.
- Settling an order of a plan whose send stage ended, which is `settle`: it abandons one that was never sent, finds one in doubt in the broker's list and looks it up by the broker's id, and gives up as `Lost` one that a whole list omits once its time in force has run out.
- Cancelling an accepted leg whose partner failed, and each order the journal holds acknowledged once the kill switch is pulled, which is `cancel`: it journals the cancel before the broker's call, journals the answer by the broker's copy, and looks a lost answer up once through `cancel_lookup`, never sending the cancel again, apart from the kill switch's repeat within its limit of 3 cancels an order a pull.

Three parts add the rest, now that `OrderPath.settle` settles an order in doubt and `OrderPath.cancel` cancels a leg left alone. [#237](https://github.com/l3a0/ithildin-runtime/issues/237) serves the kill switch for every order the journal holds acknowledged or partly filled, [#305](https://github.com/l3a0/ithildin-runtime/issues/305) cancels by the broker's id alone a row of an order a lookup leaves in doubt, a row the journal does not hold and a row of an order it holds ended, through `OrderPath.cancel_row`, and [#272](https://github.com/l3a0/ithildin-runtime/issues/272) adds a plan's own cancel and its replacement. `OrderPath.send` reads the broker's clock before each new order, as [#658](https://github.com/l3a0/ithildin-runtime/issues/658) built it. The read `Broker.account` supplies cash.

Nothing else in the package is given a broker, and only the execution worker's entry point builds one. Two tests show it. The import rule keeps every other worker out of `execution`, and a sweep of the source, `tests/test_order_sweep.py`, fails on a submit, a cancel or a search for an order, one of eight entries only the order path records, the `cancel` and `row_cancel` entries among them, a change to the path from outside it in the spellings its tests plant, or an import of an adapter. The sweep reads what is written, so other spellings pass it. The fake broker catches none of those that replace the gate, because the approval is in the journal like any other. The fake broker reads the stored journal itself, and fails a test whenever an order reaches it with no approval, with no `sending` stored, twice, or other than as planned. The adapter wraps Alpaca's SDK, alpaca-py, so a test hands `OrderPath` a fake and no module sees the SDK's types. The SDK resends a request up to three times on a 429 or a 504, so the adapter replaces its request method and sends each request once, with a timeout, no proxy from the environment and no redirect, keeping the answer's bytes.

##### What an order path takes, and what it answers

The worker builds one `Account` for each broker account and keeps it across decisions. It holds the journal, the gate, the controls and each answer the journal has not taken yet. `Account.path` gives the `OrderPath` for one decision's broker.

`send` takes a client order id and nothing else. The order, the deployment, the run, the decision time and the inputs all come from the `decision` or `close` entry that plans it, or for a contract-suite run's order its `suite` entry and the decision that entry names, so no caller can hand it an order that was not planned, or a looser limit. It answers the state the journal then shows the order in. A send that journals the order `Abandoned` and answers it says the order's strategy is off. An order the gate refused, the broker rejected or that is in doubt is an answer too, and [#146](https://github.com/l3a0/ithildin-runtime/issues/146)'s stage ends its plan on each. Anything else that stops an order halts the decision. A leg of a close follows [What the first slice builds of these steps](06-runtime.md#what-the-first-slice-builds-of-these-steps) instead.

Five rules hold whatever a step does.

1. **One call sends an order.** Only the call whose `intent` the journal took goes further. An order that already has an entry is not sent again. Its state is the answer, apart from one left `Intended` or `Approved`, which halts, and the next decision's recover journals it `Abandoned`, as [How recover settles an unfinished plan](06-runtime.md#how-recover-settles-an-unfinished-plan) says.
2. **One acknowledgement sends one order.** The account holds the acknowledgement of each `sending` entry its own journal gave, and the private submit takes it out before it does anything else. So one that was used, belongs to another order or was made up from the journal's bytes sends nothing. The journal could not tell a second use apart, because an order whose answer was not stored is still `Sending`.
3. **No approval and no `sending` is recorded on a book that moved.** Each is the entry right after the one it was decided on. A number another writer took ends the order `abandoned` and halts the decision. After the `sending`, an entry stops the order where it moves this order, halts the book, is a newer `decision` or `close`, is an `outside_fill`, which moves the book the plan was made on, or is a fill in dispute a `clear` has since ended, because no recover has compared the book with the broker since. A contract-suite run refuses to start in the last two cases, and journals nothing. Any other does not, because the gate counted every open order at its worst case.
4. **An answer is kept until the journal takes it.** After the submit the account keeps the entry that says what became of the order, alarms where the store refuses it, and tries it again before any later send and at `Account.settle`, which recover and [#146](https://github.com/l3a0/ithildin-runtime/issues/146)'s stage call before their first view, and the worker once more as its loop ends. Nothing is sent while it still fails. An alarm about a kept entry that could not be sent is tried again at each of those too, until it goes out or the process ends, and one that fails again halts nothing. An alarm a stage or the worker sends through `Account.alarm` is kept and tried again the same way, and the worker's last error names one still owed. Any other alarm of the path is tried once, and its own halt says where it could not be sent. Where the journal has come to show something else of the order, such as another writer's rejection of one this process saw accepted, or the other way round, the entry stays kept until the process ends, and what the halt says of it is written down before a restart. One exception is an answer the journal refused and whose `in_doubt` landed in its place, with its bytes, before the journal moved on. It is done, with an alarm that says both. An order that may have a `sending` stored and was stopped before the call is kept the same way, because only that process knows nothing left. An alert channel that raises anything at all changes none of this, and neither does a clock read after the call. An error the path does not expect, such as `SystemExit` from the store, may be left to replay: an answer already given stays kept, an order not yet called is left in the state its last stored entry gives it, and the worker's own alarm says the error and names no order. Three answers are let go with no entry of their own bytes, each where another writer has since said what became of the order: an accepted order whose `ack` is already journaled under the same id, a rejection of an order already `Rejected`, and one read as a doubt that is already settled, whose alarm names both. Recover's settling of an order in doubt now writes such entries, and where those bytes go is [#877](https://github.com/l3a0/ithildin-runtime/issues/877)'s.
5. **Every call halts unless the broker's `alias` names the journal's account.** Nothing raises while an account is built, because a worker that fails to start is restarted by the host and read by no person.

##### How a call names an order

Every lookup and every cancel uses the broker's order id the journal mapped from the ack. An order in doubt has no ack, so `find_order` supplies its broker id first, by the adapter's own means, as design.md's [Orders the platform did not send](../design.md#orders-the-platform-did-not-send) says.

##### How a late fill is still fetched

`fills(since)` takes a time before any fill not yet journaled, as [From when fills are read](06-runtime.md#from-when-fills-are-read) says, so a fill the broker posts late is still fetched, and some fills are read twice. Each applies once, under its broker's fill id. `View.repeats` says which of the three a fill is.

1. A repeat with the same broker's order, instrument, shares, price and time is skipped. The other fields may differ, because a second endpoint may leave one out or write it another way.
2. A repeat that differs in one of those five is journaled as a `disputed_fill` beside the first. The book then halts, naming both contents, until a `clear` naming the entry's number, journaled after it, passes the release test in `core/release.py`. The book keeps the first content before and after, as [End a fill in dispute](../what-a-person-runs.md#end-a-fill-in-dispute) says. `View.standing_disputes` lists each dispute no `clear` has released. Every other entry can still be journaled, so a dispute never holds up an answer, an abandonment or a cancel.
3. A repeat of a dispute already held is skipped, released or not, because a recover stage that halts on one reads it again at each decision. One with no shares or no price is refused as a `fill`, so a caller looks at the view's disputes first.

A fill that carries a correction identifier is refused as a `fill`, and recover keeps it as an `unmatched_fill`, until [#227](https://github.com/l3a0/ithildin-runtime/issues/227) writes the rule for one.

##### How a broker's record and what the platform did not send are kept

A broker moves cash on its own, and an order or a fill can reach the account that the platform never sent. Recover, the send stage, the sync thread and the read after the close each sort them into entries with `execution/outside.py`, through `execution/sync.py`'s one read, and the fold reads four kinds for them.

1. `outside_record` holds a fee, debit interest or a dividend inside its range, which moves the book's cash by its amount. `View.records` holds each by the broker's record id, and an identical repeat is skipped.
2. `unmatched_record`, `unmatched_fill` and `unmatched_order` each hold what no rule lets reach a book, kept as it came, with the platform's own words for why. `View.unmatched` holds each, and the book halts while any stands, naming each one.

A repeat of a held id with other content is kept beside the first as unmatched. The fold refuses a `fill` or `outside_record` entry that applies a fill or a record kept as unmatched, an applied fill later kept as unmatched, an applied record later kept as unmatched with its own content, and an order kept as unmatched that a later `ack` maps, and the reverse. An unmatched fill enters a book only through an `outside_fill` entry, as the next section says.

Like a dispute, an unmatched entry holds up no answer, abandonment or cancel, because every other entry can still be journaled beside it. The kill switch cancels every resting order, an order kept as unmatched included, as design.md's `## Decisions` records for [2026-10-31](../design.md#2026-10-31), and the pass cancels its row by the broker's id, so no hold stops a cancel, and that cancel ends no hold the entry keeps. `execution/outside.py` is the one place an `outside_record` is built, because the fold reads no range, so an old entry replays the same after a range moves. A test fails any other call to `OutsideRecordEntry` under `src`, by name, through a module or under a renamed import.

##### How a confirmed fill enters the book

An unmatched fill holds the account, and a `clear` of it moves nothing, so the book stays apart from the broker and no later decision trades. An `outside_fill` entry closes that gap. By it a person says which strategy's book the fills enter and whether the broker made the trade itself. [`ithildin fill confirm`](../what-a-person-runs.md#ithildin-fill-confirm---account-a---entries-n---strategy-s---source-brokerother---reason-why) writes one, and refuses more than the fold does, such as a fill in an instrument the strategy does not trade. The fold and every other reader hold to six rules.

1. **The fills come from the broker's record.** The entry names the numbers of the `unmatched_fill` entries, and the fold moves the strategy's position and cash by each one's quantity and price. The person supplies neither figure.
2. **One fill enters a book once.** The fold refuses an entry that names a fill already in any book, by the broker's fill id, so `Journal.record` stores none. It also refuses an entry that names any of these.
   - An entry that is no unmatched fill.
   - A fill that an ordinary `fill` entry's bounds would refuse.
   - A fill of an order the platform sent for another strategy, because it is that strategy's fill. The broker's id from the order's `ack` says so, and so does a client order id, which any unmatched or disputed fill of the broker's order carries, or an `unmatched_order` or `row_cancel` entry keeps for it. A `row_cancel` of an order the journal holds ended or not at all carries none, so the command reads the id from the stored broker read the entry names.
   - A fill of one of the platform's own orders that has not ended, because nothing would then end that order.
   - A fill of a contract-suite order, whose shares are no strategy's.
   - A switch-off that is no `strategy_off` of the same strategy, or that a later `strategy_on` ended.
3. **It counts only while the owner's record confirms it.** The entry's `record` field is the SHA-256 of a blob at `accounts/<account>/releases/<sha256>.json`, a JSON object whose `account`, `entries`, `strategy` and `source` match the entry's own. Only the owner's role can write there. `core/release.py`'s `unconfirmed` reads the blob at every view, and `release_needs_blob` does not relax it. Where the blob is missing, cannot be read or says anything else, the book halts and names the blob's key. A read the store does not answer is tried again until the call's deadline, and counts on the store's breaker, wherever execution reads the book. Only the sync thread's own three checks ask once, of whether a fill in dispute stands, of whether a read changes anything and of whether a halt is only a hold, and its next pass asks again. A cancel, the kill switch's pass and a pull of the switch still owed read no book, so each asks for the blob once and goes on without it. A cancel or the kill switch's pass can still wait for the account's lease while a send that holds it asks again, up to one deadline at each of the send's two reads of the book.
4. **It ends the hold of each fill it brings in.** `View.unmatched` still lists the entry, and `View.brought_in` says which `outside_fill` took it, so the fill needs no `clear` of its own.
5. **A repeat from the broker is skipped** where it says the same. One that differs is kept as a `disputed_fill`, which halts the book, as a differing repeat of any fill is. A pull of the kill switch that the unmatched entry still owes is still made.
6. **The rest of the platform reads the entry too.** The table below says what each reader does.

The figure below is a C4 code diagram of what holds the account, from the unmatched fill on.

```mermaid
stateDiagram-v2
    state "The unmatched fill holds the account" as held
    state "The outside_fill entry holds the account" as waits
    state "The fill is in the strategy's book and holds nothing" as counts
    [*] --> held: execution keeps a fill it cannot match
    held --> waits: an outside_fill entry names the fill
    waits --> counts: the owner's record reads back and agrees
    counts --> waits: the owner's record is deleted or cannot be read
```

**Table:** What each reader does with a confirmed fill

| Reader | What it does |
| --- | --- |
| Recover's valuation | Leaves the fill out of V where the broker dates it after V's session closed, as [When the session's valuation is built](06-runtime.md#when-the-sessions-valuation-is-built) says |
| The send stage | Halts where the entry landed between recover's book and its own read, as it does on any entry that moves a book |
| The risk gate's caller, before each order | Halts where the entry landed after the read the plan was made on, so no order goes out on a book the plan never saw |
| A contract-suite run | Refuses to start where the entry landed after the read of the decision it takes, and journals nothing |
| `journal/initial_risk.py` | Counts the fill in the position's result, and gives a position it opened no initial risk |
| The daily report | Counts how long a position it opened has been held from the earliest fill's own time |
| `ithildin status`, `ithildin halt explain` and the dashboard | Show an entry the record does not confirm as an open halt, with the key it waits on |
| `ithildin halt clear` | Refuses the entry's number and the number of a fill it brought in, because no `clear` ends either |
| Monitoring's replay | Copies the owner's record with the clears' release blobs, and names the entry where it explains a difference |

The price is three things.

1. A fill confirmed under the wrong strategy or source cannot be taken back. Deleting the owner's record halts the account.
2. An outage of that one record halts the whole book.
3. On test, shadow and paper the owner's login is what guards the record, and the agent sessions on the owner's laptop can use that login. So there the record shows that the owner's role wrote it, and not that the owner did. [#11](https://github.com/l3a0/ithildin-runtime/issues/11) settles who can write one on live.

##### What each call returns, and what is journaled first

`Journal.record` returns a `JournalAck` naming the entry's number and hash, beside the view after that entry. The private call that submits an order takes that acknowledgement alone, as [The code holds its own rules](../design.md#the-code-holds-its-own-rules-and-every-check-runs-in-production) says. The broker's cancel goes out only after the `cancel` entry's acknowledgement returns, and that acknowledgement's number is what each answer to the cancel names as `answers`.

Every `Broker` read and write returns its received bytes apart from the converted value. `OrderPath` journals a submit's bytes in the entry that says what the answer came to. A read's bytes are stored in an output file, whose hash a `read` entry journals before any value is used.

A call about one order answers an `Ack`, whose `outcome` is one of seven.

**Table:** What a broker's answer to a submit comes to

| Outcome | What it says | The entry |
| --- | --- | --- |
| `accepted` | The broker has the order, under the id it gives | `ack` |
| `rejected` | The broker refused the order | `rejected` |
| `not_sent` | Proof that nothing left, such as a connection refused before any byte | `abandoned`, and the decision halts |
| `may_hold` | The answer does not rule out that the broker holds the order, and gives no copy the adapter can read: a success the adapter cannot read, or a refusal that names the id or cannot be read. Only a submit answers it | `in_doubt`, and [no list gives the order up](06-runtime.md#an-order-the-broker-once-showed-is-never-given-up) |
| `unknown` | Any other answer the adapter cannot classify | `in_doubt` |
| `not_found` | A lookup found no order | `in_doubt` |
| `several` | A search for an order found more than one | `in_doubt` |

Six more things end `in_doubt`, and each alarms at once, except on the send stage's own submit, which alarms once its lookups end with the order still unanswered, before its next lookup on a stop, or at once where the journal cannot be read after the send, as [Send, once per order](06-runtime.md#send-once-per-order) says. Each alarm names the account by its alias, the order and when it went out. A broker's order id the journal takes is named too, where the answer is exactly an `Ack`.

1. An error the submit raises, whatever its type. An adapter's own halt does too, and then halts the decision with its reason.
2. An accepted order with no broker's id, with one another order holds, or with one the journal refuses.
3. A broker's copy of the order that differs from the order sent in its id, instrument, shares, type or time in force.
4. An answer that says two things of the order: that nothing was sent, with an id, a copy or bytes of the broker's, that it was rejected, with a copy that is not rejected or has shares filled, or that it was accepted, with a copy that is rejected. An order journaled as never sent leaves the book, so the next one would double it.
5. An answer of more than 65,536 bytes, whose first part is kept.
6. An answer that is not exactly an `Ack`, whose id, where it has one, is not exactly a `str`, whose bytes are not exactly `bytes`, or whose time is not exactly a `datetime` in UTC. A subclass is an adapter's own code, which would run wherever its value is used next.

Each read has a type of its own: `PositionsRead`, `OrdersRead`, `FillsRead`, `CashRead` and `RecordsRead`, which holds each `BrokerRecord` the broker booked on its own. A record carries the broker's own id, its kind as the adapter maps the broker's type to `RecordKind`, the cash it moved, a credit above zero, the instrument it concerns where there is one, and when the broker dated it. Each holds the pages as received, with the time each came, and says whether every page came. A read holds at least one page, since an empty answer is one the broker gave, and one past 4 MiB cannot say it is whole. The price of that cap is that a day whose list passes it halts until the cap is raised.

A read that fails raises `BrokerUnavailable`, which takes the error or its type, and carries the call's name and that type's name and nothing the broker or its library said. `OrderPath` turns any other error from a call into one, and an answer that is not exactly the read's own type, because the receive loop puts an uncaught error's text in an alarm and in a stored halt. A `Halt` an adapter raises passes through with its reason.

`orders(since)` reads a takeover's whole list, open and closed orders across every page, and the simulator's `find_order` reads it.

##### One function lists the differences from the broker

One reconciliation function in `core`, `core.reconcile(book, orders, account)`, lists every difference between a book and a broker's account. `account` is the `AccountRead` the caller stored, and `orders` are the journal's records of the book's open orders, because a book's open order carries no broker's id. It computes nothing it was not handed and reads no clock. Four stages call it.

1. Execution's recover stage.
2. Execution's send-stage sync ([#146](https://github.com/l3a0/ithildin-runtime/issues/146)).
3. Execution's read after the close, the stage `execution/close`.
4. Monitoring's reconcile stage ([#11](https://github.com/l3a0/ithildin-runtime/issues/11)).

Each decides only what to do with the differences. Execution journals its own outcomes and halts on the rest, and monitoring alarms. Each caller first halts where a read did not come whole, because a missing row would read as a difference of its own. [#10](https://github.com/l3a0/ithildin-runtime/issues/10) holds how `core.reconcile` receives a takeover's stored order list, so it can flag a late order.

Every figure is compared exactly, with no tolerance.

**Table:** What `core.reconcile` compares, in the order it lists the differences

| What | How the two sides are matched | What counts as a difference |
| --- | --- | --- |
| Positions | By instrument, the sum of every strategy's book against the broker's. An instrument the book does not hold is zero there | Other shares. An instrument the broker does not list agrees with a sum of zero alone |
| Open orders | By the broker's order id | Another instrument, signed shares, filled total, client order id, type or time in force, a broker's state other than working, an order on one side alone, one the broker lists twice, and two records the caller hands that hold one broker's id. A record of no order the book holds open is left out, so a caller hands every order that has not ended. An order the book holds open with no record handed in, or with a record that holds no broker's id, such as one that is `Approved`, is on the book's side alone |
| Cash | One figure each | Any other figure |

What a difference says to a person holds none of the broker's text. It shows an instrument where that is a name, a broker's order id where it is one the journal takes, and a client order id where it is a stamp of the platform's. The broker's own words are in `account.json`.

##### How the broker's rate limit is shared

Alpaca's trading API [allows 200 requests a minute](https://alpaca.markets/support/usage-limit-api-calls) for each account. A burst past it is refused with a 429, too many requests, and a 429 on a submit leaves the order in doubt. So every process that calls the account holds a request budget, `core.budget`, and each request takes a token from it before it leaves.

###### Why the shares stop at 75% of the limit

No measurement of the limit on paper exists, and finding it would mean drawing 429s on purpose. Alpaca's page dates the 200 to December 2022 and does not say whether paper differs from live. So every share and every bucket's tokens add to at most 150 a minute, 75% of the documented 200, and every 429 pages, naming the process, the call and the process's requests in the last minute. A 429 under the budget is the evidence that the limit is lower, or that something else spends it.

A bucket's tokens count in that sum because a full bucket can spend all of them at once on top of a minute's refill. So the busiest minute can carry a share plus 4 requests for each bucket.

###### How the shares are split

Two kinds of process call the account on paper.

1. Each execution instance, including one that runs only the kill switch because the strategy files did not load, which takes an instance's place and its share.
2. The contract-suite run, which `runtime/suite.py` builds in execution's container beside both instances.

**Table:** How the account's 200 requests a minute are shared

| Share | Of the account's limit | Each instance's share, for three instances | For two instances | What draws on it |
| --- | --- | --- | --- | --- |
| The reserve | A quarter, 50 a minute | 16 a minute, rounded down | 25 a minute | Cancels, the kill switch's pass, a takeover and execution's start, and every read and lookup those need where the reserve holds a token at that moment |
| Orders and lookups | 60 a minute | 20 a minute, rounded down | 30 a minute | New orders and every other read and lookup |
| The contract-suite run | 12 a minute, in one bucket | None | None | Every request of a contract-suite run |

Slice 1's one VM runs two execution instances, and each instance divides the shares by that count. On a VM that runs the release's layer, each instance divides by its deployment's count, which the VM's settings step writes into execution's settings file from the VM's layer. Elsewhere it divides by `INSTANCES` in `runtime/units.py`, which ships in the release. [Which environments take the release's layer from the image](07-deployment.md#which-environments-take-the-releases-layer-from-the-image) says which VMs run it. The table and the first sketch count the cluster's three as well. Each instance reads the count when it starts, so while a layout changes, two instances can divide by different counts. This doc proposes that both divide by the larger count, which nothing builds yet. The price of the suite's share is that it is held back from the instances every minute, though a suite runs only on the days it is scheduled.

**Table:** Every share and every bucket's tokens a minute, against 75% of the limit

| Instances | Each instance's orders and reserve | Each instance's tokens | The suite's share and tokens | In all | 75% of the limit |
| --- | --- | --- | --- | --- | --- |
| Two | 30 and 25 | 4 in each of 2 buckets | 12 and 4 | 142 | 150 |
| Three | 20 and 16 | 4 in each of 2 buckets | 12 and 4 | 148 | 150 |

A fourth instance would bring the sum to 156, past the 150, so a layout past three changes these figures first. `tests/test_request_budget.py` holds each sum against `core.budget`'s figures.

An instance refresh breaks these sums for its overlap. The new VM starts beside the old one, so both VMs run at once, and four execution processes each take the share sized for two. Their shares together are twice the two-instance row's, past the account's limit of 200 a minute, so a burst then can draw 429s. The overlap can meet a session in every environment, as [When a refresh may run](07-deployment.md#when-a-refresh-may-run) says. Shadow's broker is simulated, so on paper and live a 429 is a price of refreshing during a session. A 429 on a submit leaves that order in doubt until a lookup settles it, a 429 on a cancel counts as no answer, and each one pages.

The first sketch draws the split to scale, for three instances.

![Animated sketch titled “How the account's 200 a minute are shared”, drawn to scale. A grey dashed box spans the whole limit. Inside it a berry box “reserve: 50” takes the first quarter, a black box “orders: 60” follows, and a small grey box follows that, labelled “suite 12”. A vermilion dashed line three quarters of the way along is labelled “75%: 150”. Three rows follow, one per instance, each a berry box “16” under the reserve and a black box “20” under the orders, set side by side so they tile each share, with “instance 1”, “instance 2” or “instance 3” to the right. The third reserve box stops just short of the reserve's edge, and the third orders box meets the orders' edge. Two notes close it: “Each instance takes 16 of the reserve and 20 of the orders, rounded down.” and “The shares and every bucket's 4 tokens add to 148, under 150.” The finished drawing holds for 12 seconds.](../figures/rate-limit-shares.gif)

###### How a process's buckets refill

Each process holds two token buckets, one for its share of orders and lookups and one for its share of the reserve, and both are empty at the process's first request. Each refills all the time and holds at most 4 tokens, so a burst cannot spend a minute's share in a second. The contract-suite run holds one bucket, which both kinds of request draw on. A request claims its token at once, then waits until the token is due, which is no time when the bucket holds one.

One budget serves the whole process. Every broker the process builds, on every thread, draws on it, and a wait on one bucket holds nothing the other bucket needs, so a cancel never waits behind a sync read.

The second sketch follows a request through a process's two buckets.

![Animated sketch titled “One process, two token buckets”. A bucket holding three berry tokens is drawn and named “the reserve”, with a grey arrow into it labelled “refills all the time” and a dashed line labelled “holds at most 4 tokens”. An arrow brings “cancels, a takeover, the kill switch, the start, and their reads” into it, and an arrow out, labelled “takes a token”, leads to “goes to the broker”. A second bucket, “orders and lookups”, holding four black tokens, with the same refill and dashed line, takes “new orders, other reads, and a read the reserve has no token for at once” and also leads to “goes to the broker”. Last, a vermilion empty bucket with a cross is labelled “empty: a request waits inside its call's deadline, or is never sent”. The finished drawing holds for 12 seconds.](../figures/rate-limit-buckets.gif)

###### Which bucket a request draws on

The bucket follows the caller, not the broker it calls through, because the sync thread and the kill switch share one builder of brokers. A method marked `reserving` in `core.budget` draws the requests it makes on the reserve, and every other request draws on orders. A cancel the send stage makes draws on the reserve, though the stage itself draws on orders.

Only a cancel waits on the reserve, since no caller marked for it submits. A lookup or a read there takes a token the reserve holds at that moment, and otherwise draws on orders. So no lookup queues ahead of a cancel, even where the sync thread, execution's start and the kill switch look orders up at once. The lease sends one submit or cancel at a time, so a cancel on the reserve waits at most one token's refill, 3.75 seconds at three instances. A cancel may wait 5 seconds, its call's 20-second deadline less the 15 seconds it keeps for its answer, as [A wait counts inside the call's deadline](#a-wait-counts-inside-the-calls-deadline) says.

A submit has no such rule on orders, because the reads it would push aside have nowhere else to go. The sync thread's reads run on their own thread, and so does a read of the reserve's callers that found the reserve empty, so a submit that asks for its token while such reads wait on a drained orders bucket queues behind them, and where their waits add past 5 seconds, or past the order's last moment where that comes first, it is held back. It is journaled `abandoned`, and the decision halts and pages. The price is that halted decision, paid only when a submit lands inside a sync pass on a low bucket, and more often at three instances than at two, since each instance's refill is slower.

**Table:** Which bucket each caller's requests draw on

| Caller | Code | Bucket |
| --- | --- | --- |
| Recover | `execution.recover:RecoverStage.__call__` | Orders |
| The send stage | `execution.send:SendStage.__call__` | Orders |
| The read after the close | `execution.close:CloseStage.__call__` | Orders |
| The sync thread's pass | `execution.sync_thread:SyncPass.__call__` | Orders |
| The kill switch's pass | `execution.switch:KillSwitch.__call__` | The reserve |
| Execution's start | `execution.start:StartSettle.__call__` | The reserve |
| Execution's repeated look, after its start, for a send stage a VM that has ended left unfinished | `execution.start:StartSettle.ended` | The reserve |
| A cancel and its lookup | `execution.order_path:OrderPath.cancel`, `execution.order_path:OrderPath.cancel_lookup` | The reserve |
| A cancel by the broker's id, and its lookup | `execution.order_path:OrderPath.cancel_row`, `execution.order_path:OrderPath.row_lookup` | The reserve |
| A takeover | `execution.order_path:OrderPath.take_over`, `execution.order_path:OrderPath._takeover` | The reserve |
| A settle of a pair's leg in doubt before its partner's cancel | `execution.send:SendStage._settle_partner` | The reserve |

A caller marked for the reserve sends each cancel there, and none of them submits an order. Its reads take a reserve token where one is held, and otherwise draw on orders, as the shares table above says.

Each request that leaves takes a token, so each page of a paged read takes one and so does a read of the broker's clock. The simulated broker answers each list in one page, so it takes one token a call. The table below gives what each caller asks of the broker at one page a list, a row to each group of requests.

**Table:** The requests each caller makes, at one page a list

| Requests | How many | How often | Bucket |
| --- | --- | --- | --- |
| Recover's read of the account | 5 | Each decision | Orders |
| The account check's read of the account's settings, at recover and at the read after the close | 2 on paper and live, its configuration and its whitelist, or 1 where paper's caps say the whitelist is not read, and 1 on shadow | Each decision at recover, and once a session at the read after the close | Orders |
| The send stage's read of the account | 5 | Each decision | Orders |
| The send stage's orders | 2 a new order, its read of the broker's clock and its submit, 1 more for each pass of its checks made again, and 1 more for each order in doubt | Each decision | Orders |
| The read after the close | 5 | Once a session, at its last decision | Orders |
| The sync thread's pass | 5 | Each minute, on each instance | Orders |
| The kill switch's pass | Its reads of the open orders and the order list, and each open order's cancels and lookups | Each pass | The reserve for each cancel, and for a read the reserve holds a token for. Orders for any other read |

A read of the account is five requests: positions, open orders, cash, activities and fills. The account check then reads the account's settings, 2 requests on paper and live and 1 on shadow. At `drill_rest`'s decisions, 20 minutes apart, with its 2 open orders, an instance's busiest minute holds recover's 5 and the check's 2, the send stage's 5 and 4, a clock read and a submit for each order, and the sync thread's 5. That is 21 requests on paper against its 20 a minute at three instances, and 20 on shadow. Where paper's caps leave the whitelist unread, the check sends 1 request and paper's minute is 20 too. Where the bucket holds its 4 stored tokens, they carry the one request past the share, since it refills between decisions. A bucket starts empty at its process's first request, so where that request opens the busiest minute, each request waits for its token and the 21st leaves in the next minute. The busiest minute passes 15, 75% of the orders bucket's 20, whether or not the bucket starts empty, so at three instances the 75% page fires at every such decision. The price is that page at three instances, which nothing runs yet, so a layout of three changes the figures or accepts the page first. At two instances the orders bucket's 30 puts the page at 22.5, above that minute's 21, so no page fires.

###### A wait counts inside the call's deadline

Every request of one adapter call shares `CALL_DEADLINE`, 20 seconds. A takeover reads the order list only after the lease's 30 seconds and its 5-second margin, so the deadline ends 15 seconds before that. A wait for a token counts inside that deadline, so it keeps that bound. A request that moves the account, a submit or a cancel, keeps 15 seconds after its wait for its answer, Alpaca's connect and read timeouts together. A request whose token would come later than that is never sent. A submit's wait for its token also ends no later than the order's last moment, the one its checks were read against just before, so a wait never carries an order past that moment. A submit whose token would come later is held back.

The wait is a plain pause, which no stop ends, because a stop must not cut a request off between its token and its send. It needs no heartbeat, since the whole call, wait included, stays inside its 20 seconds, under the 30 past which the host's watchdog kills a worker.

Each bucket's share sets two thresholds.

1. A process pages when its requests on one bucket in a minute pass 75% of that bucket's share, once as they pass and again only after they fall back. Each bucket is counted on its own, because one bucket alone serves at most its share and its 4 tokens in a minute, which never reaches 75% of both shares together. A page's cause names the process and the bucket, so the reserve's page is never held behind the orders bucket's.
2. A request waits for its token inside its call's deadline, and one whose token would come too late is never sent.

The third sketch draws both on one bucket's share.

![Animated sketch titled “When a process pages, and when a request waits”. A line runs from a tick labelled “none” to a heavier tick labelled “the bucket's share”. A thick berry bar labelled “its requests on the bucket in a minute” fills most of it. A vermilion dashed line three quarters of the way along is labelled “75% of the bucket's share: the process pages”. Last, a note under the share's tick reads “a request waits for its token inside its call's deadline, and one whose token comes too late is never sent”. How far the bar fills is illustrative. The finished drawing holds for 12 seconds.](../figures/rate-limit-alarm.gif)

**Table:** What a request the budget held back becomes

| The request | What follows |
| --- | --- |
| A page of a list, after the first | The page is dropped and the read is not whole, as for a page the deadline cuts short |
| The first page of a list, or a read of one request | The read fails |
| A read of the broker's clock before a new order | The read fails, so the order is not sent, and the order path journals it `abandoned` |
| A submit, including one whose token would come after the order's last moment | It is `not_sent`, never in doubt, since no byte left, and the order path journals it `abandoned` |
| A cancel | It is `not_sent`, which settles nothing, so a `cancel_answer` is journaled and the order is looked up. Only the kill switch's pass sends a cancel again, and no other stage does until [#273](https://github.com/l3a0/ithildin-runtime/issues/273), so the order stays `CancelSent`, and unless a lookup settles it, past its deadline, the earlier of the cancel cutoff and 2 minutes after its first `cancel` entry since the order last left `CancelSent`, the supervisor halts the run, as for any cancel whose answer is lost. An execution instance's cancel waits on the reserve at most one token's refill, so at the table's figures this case is left to the contract-suite run, whose one bucket serves both kinds |
| A cancel by the broker's id, which the kill switch's pass sends for an order the journal does not hold | Its answer is journaled as not sent, with the budget's reason, and the order is looked up. The journal still counts that cancel as pending, so no later pass sends it again, and the pass's reason says the cancel is pending. The reason tells a person to cancel the order at the broker's site, and unless a lookup settles it, past its deadline, the earlier of the cancel cutoff and 2 minutes after its own `row_cancel` entry, the supervisor halts the run. At the table's figures the budget never holds this cancel back, as [The reserve serves one pass of the kill switch](#the-reserve-serves-one-pass-of-the-kill-switch) says, so this row is for a layout past them, where a reserve's refill and the 15 seconds a cancel keeps for its answer pass its 20-second deadline. The same holds where a lease lost before the call left such a cancel unsent |

The entry's reason for a submit, a cancel, a cancel by the broker's id and a read that fails says that the request budget held the request back, and so does each page and halt that quotes that reason, so none sends a person to look for a fault at the broker. A read that comes back not whole, and the later page of a pass whose cancel by the broker's id is pending, do not name the budget.

###### The reserve serves one pass of the kill switch

The kill switch's pass gives two guarantees, whatever the number of open orders.

1. The budget never holds back a cancel of the pass.
2. Each cancel waits at most one refill of the reserve, 3.75 seconds at three instances, from an empty reserve too. A pull often follows a restart, and the buckets are empty at a process's first request.

The two guarantees stand in place of a count of the pass's requests, as [How long a pass takes](#how-long-a-pass-takes) explains and design.md's `## Decisions` records for [2026-12-10](../design.md#2026-12-10).

Two rules of the code make both true.

1. Cancels go out one at a time under the account's lease, so at most one cancel waits on the reserve at a time. A second thread's cancel finds the lease held and stops there, before it asks the budget for a token. Without the lease, two cancels sent at once on an empty reserve at three instances leave the second held back.
2. A read on the reserve takes a token only where the reserve holds one at that moment, so no read queues there ahead of a cancel.

Three tests hold them.

1. `tests/test_request_budget.py` runs a real pass over the resting pair at three instances from empty buckets, with the broker answering each cancel and with each way the simulated broker loses a cancel. The pass's cancels draw on the reserve, nothing is held back, no request waits longer than one refill, the pass ends inside 2 minutes, and it ends done or halted as it does with no budget.
2. In the same file, lookups made on the reserve from other threads while a cancel waits leave that cancel's wait at one refill.
3. `tests/test_kill_switch.py` holds that a pass meeting the lease held by another ends with a wait that names the holder.

###### What the pass's reads do when a bucket is empty

The pass's reads and lookups take a reserve token where one is held, and otherwise wait on orders like any read. A read the budget holds back there fails as a read the broker did not answer. The pass still cancels each acknowledged order the journal holds open, whether or not its read listed it, and runs again until its cancels are done. An order in doubt waits for a later pass whose lookup or read is answered, since the pass cancels it only once a lookup or a row of the read finds it.

###### How long a pass takes

The number of open orders sets how long the pass takes, not whether its cancels leave. A pass over more orders, or beside a sync thread reading back to back, sends its later cancels later, since each read and each cancel waits its turn. The pull's own deadline is 2 minutes after the pull, or the day's cancel cutoff where that comes first. It happens to share its 2 minutes with `CANCEL_LIMIT`, how long one cancel may stay pending, and the two are separate limits. The price is a pass whose last cancel leaves after the pull's deadline. Then the page that execution has not journaled its cancels done within the deadline fires, and a person cancels what still rests at the broker's site.

A cancel's own limit is the earlier of the cancel cutoff and 2 minutes after its first `cancel` entry since the order last left `CancelSent`. A cancel sent again does not reset it. So the number of other open orders adds nothing to it. Where the broker loses a cancel's answer, the pass looks the order up before it sends the cancel again. A lookup that fails leaves the cancel pending and sends it no more, in this pass or a later one, and the budget holding the lookup back is one way it fails. What follows is what follows any failed lookup of a cancel: a later read or lookup may settle the order, and otherwise the page for a cancel left pending past its deadline fires and the run halts, as [Alarms on the order path](../halts-and-drills.md#alarms-on-the-order-path) says in its row for a cancel the kill switch's pass waits on, left pending past its deadline.

The pass is held to the two guarantees rather than to a count of its requests over the most open orders the hard caps allow. A count has to follow the orders open, the answers the broker loses, a takeover of the lease that fails and is tried again before each later cancel, and how busy the orders bucket is, and two counts written so far each missed one of those. A cancel by the broker's id for a row the journal does not hold is beyond the journal's count, and its own deadline pages too.

###### How the budget and the breakers sit together

The broker's breaker counts what calls tell it about the broker, and the budget holds back requests before they leave. Three rules keep the two apart.

1. A breaker's refusal of new work comes before any call, so it takes no token.
2. A call any of whose requests the budget held back is not recorded, so the breaker neither counts it as a failure nor clears its count on it, and a flood the budget absorbs opens no breaker. A paged read whose first page the broker answered is not recorded either, which leaves the breaker as cautious as it was.
3. Neither holds back a cancel or the kill switch's pass beyond the rules above. An open breaker still sends each cancel it is handed, and the reserve serves the pass.

Shadow's and paper's brokers draw on the budget, and so will live's once live builds one. A backtest's clock reads the machine's own timer, so a budget there would sleep in real time, and a replay answers from stored calls. So neither carries a budget, and the budget's own tests stand in for them, as they do for Alpaca's adapter.

**Table:** What a broker 429, its answer for too many requests, does on a submit and on a cancel

| The call | What the 429 means | What follows |
| --- | --- | --- |
| A submit | The order is left in doubt | A lookup settles it like any other order in doubt |
| A cancel | A refused cancel, where that account's latest scheduled contract-suite run shows a 429 on a cancel is definite, which this doc proposes as the evidence. Otherwise the answer counts as lost | An alarm. Where the 429 is definite, execution journals a new cancel first and sends it under the lease, inside the reserve, and each such cancel counts toward rule 6's written number and its clock. This doc proposes both, and that the clock runs from the first cancel's entry since the order last left `CancelSent`. Where it counts as lost, the rule for a cancel whose answer is lost applies. In either case no stage resends a plan's own cancel, as rule 6 of [Faults are expected](../design.md#faults-are-expected-and-the-platform-checks-itself-while-it-runs) says. No stage resends any cancel until [#273](https://github.com/l3a0/ithildin-runtime/issues/273) builds the resend and this retry, so today a 429 on a cancel reads as a lost answer, and the cancel is looked up once and not sent again |

#### The risk gate holds no state of its own

The gate keeps nothing from one check to the next, and reads no store, no clock and no mode. It is built with the stress records, which its release carries. Every check is handed the rest of what it weighs, and the diagram shows where its inputs come from, as the parts below describe. `OrderPath` does the reading.

The figure below is a C4 component diagram.

```mermaid
flowchart LR
    order["The order"]
    snapshot["The snapshot"]
    file["The risk model's constraints file"]
    now["The Clock port"]
    journal["The journal"]
    book["The book"]
    inputs["GateInputs"]
    caps["The hard caps blob,<br/>which only the owner can write"]
    v["The session's valuation file"]
    stop["The loss stop's records"]
    records["The stress records,<br/>which the release carries"]
    gate["The risk gate's check"]
    verdict["A Verdict"]
    halt["A halt naming the input"]
    order --> gate
    snapshot --> gate
    file -->|"one strategy's Constraints"| gate
    now -->|"now, as the send stage reads it"| gate
    book --> gate
    inputs --> gate
    journal -->|"OrderPath replays it<br/>just before each check"| book
    journal -->|"for the close after a broker's trade,<br/>OrderPath reads the entry that plans it"| inputs
    caps -->|"core.parse_caps reads it before each check,<br/>and halts on a field it refuses"| inputs
    v -->|"OrderPath reads the file's Valuation"| inputs
    stop -->|"OrderPath reads the stop's state before each check"| inputs
    records -->|"the gate is built with them<br/>and holds the caps to them"| gate
    gate -->|"an input is absent, stale or invalid"| halt
    gate -->|"every input is sound, and the tighter<br/>of each limit and its cap applies"| verdict
```

##### What the gate is handed

`check` takes six things, and `loss`, which reads the day's loss with no order, takes all but the first. Of the constraints and the caps, `loss` reads only each `loss_stop`, and it reads no stress field, no net cap and no stress age. The order path calls `loss_against`, which takes the stop itself in place of the constraints and the caps, because it reads each strategy's `loss_stop` from its `[risk]` section and the caps' from their blob, so that a halted risk stage leaves the loss readable. All three go through one measure of the loss, and the smaller of the two stops comes from `core.smaller_stop`, which `tighten` calls too.

1. The order.
2. The snapshot.
3. The strategy's `Constraints`.
4. `now`, the send stage's reading of the `Clock` port when it hands the order over, the history clock in a backtest, which the gate compares with the cutoff.
5. The book, which the journal's replay gives. It names each instrument with an order in doubt, and each entry that corrected it. The order path hands the whole account's book, a contract-suite run's orders included, so every cap counts them.
6. A `GateInputs`, which holds the hard caps, the session's `Valuation`, the loss stop's state and, for an order of the close after a broker's trade, a `PlannedClose`. That holds two fields of the `close` entry that plans the order: its strategy and its orders. `GateInputs` also names the strategy whose stress record holds the caps for a contract-suite run's order, and the strategies' book alone, on which the day's loss is measured, because V values that book alone. The gate halts where that book was read through another journal entry than the book it checks, or holds an instrument the checked book's marks leave out.

`OrderPath` reads the loss stop's state and hands it to the gate, as [What happens when the stop fires](06-runtime.md#what-happens-when-the-stop-fires) says. For an order of the close after a broker's trade it reads the `close` entry from the journal, never from the order or a caller, under the rule that a broker's own trade closes the whole position ([A fill is measured from the decision](../design.md#a-fill-is-measured-from-the-decision-and-a-position-depends-on-a-market-it-does-not-control)). [Which orders a stop refuses](06-runtime.md#which-orders-a-stop-refuses) says when that entry covers the order and what the gate then lets past. The gate needs no field for the owner's confirmation, because the book already halts on an `outside_fill` the owner's record does not confirm.

Every argument of `check` is journaled with its verdict, by value, by hash, or for the book, the order and a close entry by an earlier entry, so that the verdict can be computed again. The stress records are no argument and no entry holds them, so the verdict carries `stress_move`, the one the check used. The `verdict` entry and [the view through the entry before it](#a-view-is-one-reading-of-the-journal) are that form, and `OrderPath` journals it. `rebuilt` in `tests/support/order_world.py` works a sent order's answer out again from its `verdict` entry alone, with the second implementation in `tests/support/gate_oracle.py`.

##### What halts and what refuses

A halt says an input is absent, stale or invalid, so nothing can be concluded. A refusal says a limit worked. The gate raises every halt before it answers, so a refusal never hides one. The one state read as a refusal is a stop whose state could not be read, as [Which orders a stop refuses](06-runtime.md#which-orders-a-stop-refuses) says.

A refusal names the first of these that applies, so the same order always names the same limit.

1. A close entry that does not cover the order it plans.
2. The stop, in any state but absent, whoever placed the order. A fired one refuses no order its close entry covers, and one that could not be read refuses that order too.
3. An order in doubt on the same instrument.
4. An order that names no strategy, which has no position to count a worst loss against.
5. The seven limits, in the order of the table below. A figure at its limit passes, for all seven. Between the loss stop and the market-on-close cutoff the gate reads one state, `SPLIT`: an order that adds on an instrument for which the snapshot holds a known split row whose first session is on or after the decision's, on bars that leave it unaccounted for, as the design doc's rule that [a split reads as neither a gain nor a loss](../design.md#a-backtest-names-what-it-could-not-have-traded-and-each-model-states-how-it-fails) says. It carries no figure.

`Verdict` carries what a person needs to see why: the figure and its bound, whether the order adds, the strategy's worst loss with the order counted, the stress move the check used, the day's loss, and each of `max_position`, `max_gross` and `max_net` that is past. Figures are compared exactly and rounded only to be recorded. A worst loss rounds up, so it is never recorded smaller than it is. A verdict that contradicts itself, such as an approval that names a limit, raises an error as it is built.

##### How the gate values the book

`OrderPath` replays the book from the journal just before each check. So the gate counts every order already approved or sending, including those of an earlier attempt, each at its worst case for each limit. The order being checked is not yet in that book, and one whose id already is halts, because checking it would resend it.

Each instrument has one price, its **mark**, through `core.mark`. It is the midpoint of the instrument's quote where the snapshot holds one, and its newest daily bar's close where it holds none. The alpha model's signal reads it too, as [Which price a decision reads](01-introduction-and-goals.md#which-price-a-decision-reads) says. The day's loss is measured from V, the account's valuation at the prior session's closes, so a mark halts unless its price is of a session later than V's and no later than the decision's, and unless a quote's older stamp is later than V's close. A quote captured today can carry a stamp at or before it, under a maximum age longer than the night, and a book marked there would read no loss. The mark holds this and not the judge of a quote. A stamp later that evening passes, and how old one may be is its strategy's written maximum. A quote beside a bar of the decision's session halts, because nothing says which of the two is the mark. The gate judges the quote as of its own `now`, as [When the age is measured](03-context-and-scope.md#when-the-age-is-measured) says. `core.mark` halts on any daily bar of the instrument that ends or was knowable after the decision. It also calls `Snapshot.require_fresh()`, so once any instrument is priced, one that is not fresh halts.

A market order for the day needs a quote of its instrument, and the gate halts on one whose snapshot holds none. Without a quote its mark is the day's bar, a close the order never trades at, so it would go out at a price nothing checked. The check reads the order's own instrument alone. From data's own snapshots this is a decision at the close, because before the close data halts on an absent quote. Where the instrument's newest bar is the valuation's session, the gate halts first on its missing mark. The halt names the order, the instrument and the decision, and says the strategy decides earlier or sends `market_on_close`. A market-on-close order trades at the close, so it needs no quote.

##### What each limit compares

Each instrument has a range: what the account would hold if only its open sales filled, and if only its open buys did, the order included. `core.exposure` gives it, for the account or one strategy. An order already open counts at its unfilled remainder, and never twice.

**Table:** The seven limits, the exposure each bounds, and how it counts

| Field of `Constraints` | What it bounds | What the gate compares | Reads a price |
| --- | --- | --- | --- |
| `max_order_qty`, per instrument | One order's shares, such as one sized on a wrong price | The order's size | No |
| `max_position`, per instrument | Shares held in one instrument | The order's instrument, at the end of its range further from zero | No |
| `max_gross` | The account's dollars, long plus short | Each instrument's further end at its mark, summed | Yes |
| `max_open_orders` | Orders approved that have not ended | Every open order, and the one being checked | No |
| `max_net` | A leg left alone under the stress move | Every low end summed at its mark, and every high end, signed across instruments, whichever sum is further from zero | Yes |
| `loss_stop` | The day's loss past which every order is refused, apart from one its close entry covers | V less the strategies' cash and each of their positions at its mark, with a contract-suite run's share left out | Yes |
| `moc_cutoff`, in minutes before the close | A market-on-close order sent too late to cancel its partner | The instant that many minutes before the close, against `now` | No |

`max_net` and the worst loss assume the stress move, as [the hold leaves it](#how-the-caps-are-held-to-the-stress-moves-record). `loss_stop` assumes nothing about a price between two decisions, so a loss can pass it by whatever the price moves in that time. The other five assume no move and bound what is sent or held.

The **worst loss** a verdict carries is the strategy's own: each leg's range, the order included, at its further end and its mark, summed over legs, times the stress move. A larger loss an exit rule fixes at a price level would count too, and the gate reads none, because no strategy that runs has such an exit ([#33](https://github.com/l3a0/ithildin-runtime/issues/33)).

##### Which orders go out past a limit

An order either adds or only reduces, as `core.classify` says, under [What may go out while a limit is past](../design.md#rule-9-what-may-go-out-while-a-limit-is-past).

1. **One that adds** is refused while `max_position`, `max_gross` or `max_net` is past with it counted.
2. **One that only reduces** goes out past them, unless in some case of which other open orders fill it makes net larger and past its limit. A sale moves the sum of the low ends and a buy the sum of the high ends, so the gate reads that one sum before and after the order. A larger breach at the other end would hide the change, so that end is not read. Equal is not larger.

**Table:** Orders under one limit of 50, at marks of 1

| Limit | Book | Order | What decides | Answer |
| --- | --- | --- | --- | --- |
| `max_position` | Long 100 | Sale of 30, or of 100 | It only reduces, and the further end stays 100 | Passes |
| `max_position` | Long 100 | Sale of 101 | It crosses zero, so it adds | Refused at 100 |
| `max_gross` | GLD 100, USO 60 | Sale of all the GLD | It only reduces, and the further ends still sum to 160 | Passes |
| `max_net` | GLD 100, USO −30 | Sale of all the GLD | The low sum shrinks from 70 to −30 | Passes |
| `max_net` | GLD 120, USO −55 | Sale of all the GLD | The low sum shrinks from 65 to −55, past the limit and smaller | Passes |
| `max_net` | GLD 100, USO −30, all the GLD's sale working | Buy of all the USO | The high sum grows from 70 to 100, because the sale may not fill | Refused at 100 |
| `max_net` | GLD 100, USO −60 | Sale of all the GLD | The low sum grows from 40 to −60 | Refused at 60 |
| `max_net` | GLD 60, a buy of 100 GLD working, USO −60 | Sale of 60 GLD | The low sum grows from 0 to −60. The high sum stays 100 and would hide it | Refused at 60 |
| `max_net` | GLD 100 alone | Sale of 100 USO, its missing leg | It adds, and net is already past | Refused at 100 |

##### How the gate reads the cutoff

`moc_cutoff` is minutes before the close. The one calendar function in `core` turns it into a UTC instant from the decision's own session's close, so an early close moves the cutoff, and the gate compares only that instant. The gate refuses a market-on-close order past it, at the time execution hands it. That refusal is a backstop to execution's own clock checks, which journal an order past the cutoff `Abandoned`, as [Strategies, schedules and decisions](../design.md#strategies-schedules-and-decisions) says.

##### Where the limits come from

The caps are first held to the stress records, as [How the caps are held to the stress move's record](#how-the-caps-are-held-to-the-stress-moves-record) says. Each limit then has two sources, and the tighter applies: the constraints the risk model writes for a strategy, and the hard caps only the owner can write, in the form [The hard caps blob](08-crosscutting-concepts.md#the-hard-caps-blob) gives. The risk stage stores the tighter, as [The risk model writes each decision's limits](#the-risk-model-writes-each-decisions-limits) says, and the gate takes the tighter again itself, through `core.tighten`. So no `Constraints` can loosen a cap the gate is handed. `OrderPath` reads the blob as each order's send begins and again among the checks right before the broker call, and an order for which a limit changed between the two goes no further, so a cap the owner changes binds at the next one.

`core.tighten` first checks every field of both sources. Each must be present, finite and of the sign the field expects, and its caller halts otherwise, naming the source and the field. Nine checks go further.

1. The share lies strictly between 0 and 1, so 1 typed for 1% halts.
2. The stress move lies inside its sane range, whose lower end is above zero.
3. The stress move's vintage is a SHA-256, and its age a whole number of days from 1 to 365, since a larger one would switch the next check off. The gate and the risk stage halt a decision later than its last session plus that age. A last session after the decision passes this check, and [the hold](#how-the-caps-are-held-to-the-stress-moves-record) asks that it be the record's own.
4. V is above zero.
5. `max_order_qty` is at or above `max_position` for each instrument, since a lower one would refuse that position's only exit.
6. The two share caps of one source limit the same instruments, and the constraints' instruments are among the hard caps'. An order on an instrument the two do not both limit halts.
7. Each count, `max_open_orders` and `moc_cutoff`, is below 2**53, the largest a record can hold.
8. The share step is written as one of ten forms, 1, 0.1 and so on to 0.000000001. One written 1.0 halts, because a count rounded to its places would hold a tenth of a share.
9. The loss stop is above zero. V is rounded to four places and the book's cash is not, so a stop of zero would fire on the rounding: 0.333333333 shares bought at 57.1237 leave V 0.0000333 above the cash.

**Table:** Which value of each pair applies

| The pair | The one that applies |
| --- | --- |
| A maximum | The smaller maximum |
| The net cap, where the hard caps' is the share of V over the stress move the hold leaves, rounded down | The smaller |
| The loss stop | The smaller loss |
| The cutoff | The earlier cutoff, which is the larger number of minutes |

The price is that a limit is set in two places.

##### How the stress move is measured

`core/stress.py` holds the calculation, which reads bars and no store. A move over n sessions is |C(t+n) − C(t)| ÷ C(t), where C is a leg's close. It is one division that rounds up at eight places, so the rounding never raises the net cap. The prices carry float noise of their own, which is left standing. The stress move, **m**, is the larger of the largest move over one session and the largest over two sessions, across the legs, and the record names the move that set it and keeps the largest one-session move beside it. Moves are compared as rounded. Within one count of sessions a tie goes to the earliest date and then to the first leg by name, and where the two counts tie, the record names the two-session move.

1. **No move crosses a change of series**, which [A lookback that crosses a change of series](../design.md#a-lookback-that-crosses-a-change-of-series) defines. Every bar from the move's first to its last is of one series, and each move left out is listed. Two series can be on two scales, and a step of eight left in would read as a move of about 7.0. The price is that a move of the market across the change is in no m, so whoever commits a record reads each one left out. The command refuses a read across a seam nobody named, including the one change data passes from Schwab's import to captured bars.
2. **Legs may begin on different sessions and end on one.** A leg cut to a younger one's start can lose the move that sets m.
3. **It halts**, naming what is wrong, on a session missing or repeated, a close at or below zero, a leg with no bar or with no move left, legs whose last sessions differ, and an m of zero.

A leg can move further in one session than in two, when a neighbouring session partly reverses the move, so m takes the larger. Over the Chan vintages, 2006-04-26 to 2012-04-09, GLD's largest one-session move, 11.29% on 2008-09-17, is larger than its largest two-session one, 10.19%. USO still sets m at 17.98%, from 2008-12-30 to 2009-01-02, above both. In Yahoo's daily history, which [l3a0/marketlake#1043](https://github.com/l3a0/marketlake/issues/1043) measured, SPY's largest one-session move, 14.52%, is larger than its largest two-session move, 13.98%. The record of a strategy of SPY and QQQ still takes QQQ's two-session move of 17.09%, and the strategy's caps take the S&P 500's two-session fall of October 1987, 24.57%, which is larger, as design.md's `**Why the caps of funds on the S&P 500 and the Nasdaq-100 reach back to 1987.**` says. These figures are exploratory. `tests/test_stress.py` pins the Chan figures, and [#240](https://github.com/l3a0/ithildin-runtime/issues/240)'s record will pin SPY's and QQQ's.

The command `python -m ithildinruntime.runtime.stress_move` reads the bars and prints one record, and [Measure a stress move](../what-a-person-runs.md#measure-a-stress-move) says how to run it. It reads through `data.LakeSource`, the read every decision makes, in three steps.

1. **Each leg's start.** A leg starts at its own `[data.first_sessions]` date, and no option moves it, because a later start lowers m. So the command first reads each leg alone, over the two sessions that end at its start, and data halts there if the lake lists an earlier partition, as [Where each series starts](../design.md#where-each-series-starts) says.
2. **Each series' span.** A `--seam` names each session a new series starts on. Each span between two seams is one read, so each read holds one series, data halts on a seam nobody named, the command refuses the one change data passes, from Schwab's import to captured bars, until that seam is named too, and the move rule judges each series against its own returns within that span. A leg whose series runs on past a seam has its move across it counted in m and judged by no read. The command refuses a named seam at which no leg changes series.
3. **The moves**, over the spans joined, so a seam one leg does not change at leaves nothing out on it.

Every read is at a stale lag of 0 and of one manifest, and any other manifest refuses the run. The price is that an import of days before a leg's start refuses each run until the strategy's file names the new start.

##### How the caps are held to the stress move's record

Nothing in the caps' own range tells a measured m from a mistyped one, and an m too small lets a lone leg lose more than the share the owner set. So each measurement leaves a record in a tracked file, or in the [strategy bundle](../design.md#where-a-strategy-comes-from) of the strategy it is for, as [The stress move's record](08-crosscutting-concepts.md#the-stress-moves-record) says, and `core.hold_to_record` holds the caps to those records. The gate's `check`, the risk model and portfolio construction each call it before they tighten a limit, and each is handed the records the release carries. So sizing and the gate read one net cap and one m.

The figure below is a C4 component diagram.

```mermaid
flowchart TB
    caps["The hard caps,<br/>which the owner writes"] --> hold["core.hold_to_record"]
    records["The stress records,<br/>which the release carries"] --> hold
    written["One strategy's constraints"] --> hold
    hold -->|"the caps name no record,<br/>or one they disagree with"| halt["Halt, naming what is wrong"]
    hold -->|"the caps agree with<br/>the record they name"| held["The held caps, whose m is<br/>the largest of their own<br/>and each record that counts"]
    held --> gate["The gate's check<br/>reads them"]
    held --> risk["The risk model<br/>reads them"]
    held --> portfolio["Portfolio construction<br/>reads them"]
```

It first makes the checks `core.tighten` makes of the constraints and of the caps, in the same order. Then it halts on each of these.

1. A file of records that cannot be read, or one that holds none.
2. A `stress_vintage` of no record of the constraints' strategy.
3. A record that is withdrawn, quoting its reason.
4. A record whose legs are not exactly the instruments the constraints limit, since no measurement read the odd one.
5. A `stress_through` that is not the record's last session.
6. A `stress_move` below the record's.
7. A larger m, of any record that counts, above `stress_high`.

It gives back the caps with m the largest of their own and of every record that counts. A record counts when it is of the strategy, is not withdrawn, and names as the leg that made its move one the constraints limit. Its other legs do not matter, because that leg made the move. So a record can only tighten, and `Verdict` carries the m the check used.

The gate's `loss` does not hold the caps, because the day's loss reads no m. It reads no other stress field either, and no stress age. So where the owner rewrites the caps after the risk stage has run, with a stress move the hold refuses, one outside its range or one past its age, the loss is still read. A move outside its range or past its age then halts the decision at the send stage's step 5 once the loss reads inside its stop, and an order the hold alone refuses halts at `check`.

The price is seven things.

1. **A raised record binds at once, and a release rolled back or a withdrawal releases it at once.** The net cap then grows with nothing halted. So the owner writes the caps' own `stress_move` up to a raise before its release runs, as [Raise the stress move](../what-a-person-runs.md#raise-the-stress-move) says, and [#11](https://github.com/l3a0/ithildin-runtime/issues/11) alerts while the held m is above the caps' own.
2. **A release rolled back past the record the caps name halts every order**, as one rolled back past a new cap does.
3. **A backtest can read a move its past could not have known.** A last session after a decision passes, because test 1's decisions run from 2006 to 2012, and a larger record binds whichever one the caps name. A result run while a record that counts ends after its first decision names each such record's last session and the m it was held to. It says how many sizings were cut by `max_gross` or `max_net`, how many halted at zero shares and how many orders `max_net` refused, because a larger m can shrink a target and leave no order to refuse. It says that every worst loss reads that m. It is labelled exploratory, and says it read a move after its decisions.
4. **The caps hold one vintage for an account.** Two strategies of other legs never share a vintage, so each strategy the named record is not of halts. With the smaller m's record named, the gate alone would approve that strategy's order against a book that holds the larger's leg. What stops that is the risk stage's halt on two strategies. So the change that lifts it says which record the caps name, with that case in its test.
5. **A larger record can refuse both exits of a pair already held.** A pair cut to the older cap can have each leg past the new one, and closing either first can then widen net. [Raise the stress move](../what-a-person-runs.md#raise-the-stress-move) has the owner look first.
6. **A leg the strategy holds and the constraints do not limit counts at the m of the legs they do**, whatever its own record holds. Portfolio construction halts on a held leg its forecast does not name, so no order forms.
7. **While the risk stage halts on the records, the send stage reads the day's loss after that halt.** It reads each strategy's stop from its own `[risk]` section and the caps blob, and no output of the risk stage, so a loss past the stop still fires it. What stays untested is a decision whose loss cannot be read at all, such as one whose data or recover halted. Such a decision holds the account until a person clears it, under the cause `loss_unread`, on the hold [#309](https://github.com/l3a0/ithildin-runtime/issues/309) built, unless the account has never sent an order, or its caps set `release_needs_blob` to `false` and list `holding_causes` without it.

#### A held-out window is loaded after its record is stored

A load nobody recorded cannot be recovered later. So `runtime.held_out_load` stores each load's record before it reads a price, and hands over prices that record covers and no others. The rule behind it is that [a held-out window is spent once it is loaded](../design.md#a-backtest-is-judged-against-its-position-bias-and-a-significance-test-is-built-where-its-null-holds).

The figure below is a C4 dynamic diagram of one load that nothing refuses.

```mermaid
sequenceDiagram
    participant R as The research run
    participant S as runtime.held_out_load
    participant G as GitHub
    participant B as marketlake's<br/>backup bucket
    participant L as The lake
    R->>S: asks for a span and<br/>names its written test
    S->>G: checks the list and the<br/>written test against main
    S->>B: checks it is the right place and reads the stored records
    S->>L: checks the manifest lists each bar from the right file
    S->>B: creates the record at the next number
    B-->>S: confirms it holds the record
    S-->>R: hands over the reader, with its label
    loop each decision
        R->>S: asks for the decision's bars
        S->>L: checks the manifest is unchanged and reads the bars
        S-->>R: returns the bars
    end
```

The figure leaves out four cases.

1. A check drawn above the create that fails refuses the load, before a record is stored or a price is read.
2. Another load can take the number first. The step then reads the records again and tries the next number.
3. The bucket can give no answer to the record. The step then reads the number back, and hands nothing over unless it finds its own bytes there.
4. A manifest that changed after the record, or a read the record does not cover, is refused. The record stays and counts as a load. A run can hold the manifest it was handed and read it once, as the one test of `chan_bollinger` does. It then does not see a later change, and each price file is still checked against the manifest the record names.

The record names its bars by one SHA-256, `core.vintage_of`, the form a stress record's vintage takes. `LoadRecord` in that module holds each of its fields. The one test of `chan_bollinger` saves its result beside the record, under `ithildin-runtime/held-out/results/`, before it works out a figure, as [its written test](../../research/chan_bollinger/later_years.md#what-is-saved-and-what-may-be-repeated) says. [Hold out a window, and load one](../what-a-person-runs.md#hold-out-a-window-and-load-one) holds what a person does before a load and after a refusal, and what it costs.

#### The risk model writes each decision's limits

Portfolio construction sizes a target within the limits, and the gate refuses an order that would go past them. So the limits have to be stored where portfolio construction can read them before it sizes. The risk stage does that. It is one stage for the whole deployment, named `risk`, because it reads the account's book.

##### What the risk stage reads and stores

It reads four files, each holding one entry.

**Table:** The four files the risk stage reads

| File | Stored by | Holds |
| --- | --- | --- |
| `snapshot.json` | Data | The decision's `Snapshot` |
| `book.json` | Execution's recover stage | The decision's `Book` |
| `caps.json` | The same | The `HardCaps` as recover parsed them, with the owner's blob named by its key and SHA-256 in the file's header |
| `valuation.json` | The same | The session's `Valuation`, which gives V |

It stores `constraints.json`, one `Constraints` per strategy. Each limit there is already the tighter of the strategy's own and the hard cap, through `core.tighten`. So `max_net` is the smaller of the strategy's and the share of V over the stress move the hold leaves, and a target is sized within a net cap no tracked file holds.

The stage never reads the owner's caps blob, which the owner can rewrite between two attempts at one decision. It reads the caps recover stored, so a second attempt writes the same bytes. `OrderPath` still reads the blob as each order's send begins, and hands the gate what it read. The price is that a cap the owner lowers after recover has run binds at the gate and not in the sizing, so a target sized within the older cap can be refused there.

##### Where a strategy's own limits come from

A strategy's own limits are the `[risk]` section of its tracked file, or of its settings in a [strategy bundle](../design.md#where-a-strategy-comes-from), which holds every section this page puts in a tracked strategy file. The `[risk]` section holds each field of `Constraints` but the strategy's name, with the two share limits as tables keyed by instrument. `risk/model.py` holds the form. A limit there is what the strategy was tested under, and a hard cap is what the owner allows, so a limit in a tracked file only tightens. A test asserts that no tracked strategy file holds a field only the hard caps have, such as `share` or `stress_move`, a key named `holds` or `account`, or the text `accounts/`.

##### What halts the risk stage

A halt in data's result or in recover's is passed on. Every other halt the handler meets is the stage's own result, whose header names each result and file it had read and storage had accepted. The receive loop stores the few it raises itself, such as a decision whose strategies are not the table's, with no input named. The stage halts on each of these.

1. A `[risk]` section that is absent, leaves a field out, holds one the form lacks, names other instruments than the strategy's in a table, or holds a value `core` refuses. The check runs at each decision, so a bad section stops this stage and never the worker's start.
2. An input with no result or one storage refuses, a result that lists one of the four files other than once, a file storage refuses or that holds other than one entry, and a snapshot of another decision.
3. Caps or a valuation that `core.tighten` refuses, caps [the stress records do not hold](#how-the-caps-are-held-to-the-stress-moves-record), a V of any session but the one before the decision's, and a stress move past its age. A file of records that cannot be read halts each decision, and never the worker's start.
4. A book the snapshot cannot mark, for each instrument with a position or an open order, because no limit in dollars can be read for it. Its quote is judged at the decision time, because the stage reads no clock.
5. Two strategies in one deployment, because what scope each one's limits take is not decided.
6. A write storage refuses, such as constraints already stored with other bytes.

The stage does not hold V against the book's corrections or the entry it was replayed through, and does not check the book's open orders or orders in doubt. The gate does, at the send stage, so a target sized on a V the gate refuses sends nothing.

#### The book comes from the journal

The journal's entries, applied in order from the first, give the account's `Book`. The broker's positions, open orders and cash are read only in the places [The current book comes from the journal](06-runtime.md#the-current-book-comes-from-the-journal) lists. `Journal` lives in a package of its own, `ithildinruntime.journal`, which imports only `core`. Execution, monitoring, the supervisor and the `ithildin` tool are the only code that may import it. [The journal](08-crosscutting-concepts.md#the-journal) lists the writers that append to the journal.

##### What the book holds

**Table:** Each field of `Book`, and what the entries make it

| Field | What it holds |
| --- | --- |
| `positions_by_strategy` | Each strategy's shares of each instrument, where they are not zero. A fill is filed under the strategy of its order |
| `open_orders_by_strategy` | Each order the gate approved that has not ended, at its unfilled remainder. An order only intended is not in the book, so the order being checked is never counted twice |
| `cash` | The opening cash less each fill's signed shares times its price, plus each `outside_record`'s amount, exact, with no rounding |
| `replayed_through` | The number of the last entry |
| `in_doubt` | Each instrument with an order that may or may not be with the broker. A `sending` entry with nothing after it is one |
| `corrections` | One `Correction` per entry that moved cash or a position by anything but the platform's own fill or a listed broker record, in order. No kind built so far is one, since an `outside_record` is a listed record, so it is empty until [#227](https://github.com/l3a0/ithildin-runtime/issues/227) builds a correction of a fill |

The gate reads two facts from `corrections`: the newest correction's number against the valuation's, and the newest one that moved a position against the close of the valuation's session. Both hold the close after a broker's trade as they hold any order. A broker's trade the owner confirmed is no correction, because its fills enter the book as fills. The book carries no realised profit, because nothing reads one.

##### A view is one reading of the journal

`Journal.view()` reads to the journal's end and returns a `View`: the book, each order with its state and the entries that moved it, each decision, broker read, fill and dispute, and the number and hash it was read through. It reads to the end before it returns, so nothing is acted on ahead of a later entry's check, and an entry that halts stays unread and halts the next view too. A call with nothing new costs one listing.

A view never changes. It copies the positions, the cash and every order that has not ended, which do not grow with the journal. Orders that ended, decisions, reads and fills are kept once, and a view shows none whose entry is past its own.

`view(through=n)` gives the reading at an earlier entry, folded from the first, with nothing past it checked or folded. A `verdict` entry names the entry before it as its `book`, so that view holds the book and the order the gate was asked on. The entry holds the rest of what the gate was handed, but no entry holds the stress records it was built with, so the verdict's own `stress_move` stands for the caps' where its answer is rebuilt.

##### Nothing is stored that a replay would refuse

A halt at replay ends the account, because no entry can be deleted. So `Journal.record(view, record, at)` is the one way a writer adds an entry, and it works in these steps.

1. It builds the entry after the view it was handed, and no other, so a step is stored only on the reading it was decided on.
2. It applies that entry to the view in memory, and raises `Halt`, storing nothing, where a check fails or where the positions, the open orders or the cash would hold a value no record can hold.
3. It appends. A refused append leaves nothing in memory. Where another writer's entry holds that number, it raises `NumberTaken`, and the caller views the journal again and decides again.
4. It returns the acknowledgement and the view after the entry, which is never read back.

One `Journal` acknowledges one number once. Two calls on it that build the same bytes, as two threads under a history clock can, do not both hold it, so they cannot both send. Two `Journal`s stay apart by their writers, so each one that records has a writer of its own, in one process and across processes. A call whose answer was lost is safe to repeat, because it builds the same bytes. `record` halts for a `Journal` built with no writer, as a reader is, and on a view another `Journal` gave.

The figure below is a C4 dynamic diagram of one call.

```mermaid
sequenceDiagram
    participant W as The writer
    participant J as Journal
    participant S as BlobStore
    W->>J: asks for a view
    J->>S: lists the keys after the last entry it read
    S-->>J: the new keys
    J->>S: gets each new entry
    J-->>W: the view through the newest entry
    W->>J: records a step on that view
    J->>J: applies the entry to the view in memory
    alt a check fails
        J-->>W: halts, with nothing stored
    else every check passes
        J->>S: creates the entry at the next number
        alt another entry holds the number
            S-->>J: refuses the key
            J-->>W: says the number is taken
        else the number was free
            S-->>J: stores the entry
            J-->>W: the acknowledgement, and the view after the entry
        end
    end
```

##### An empty journal is never a flat book

A journal with no entry halts when its book is read, because it looks the same as a wrong account or a lost store. Entry 1 is an `opening`, which names the account and its cash, and a journal whose first entry is another kind, or which holds a second `opening`, halts at the view. A person writes it on shadow and paper. The only other way to know an account is new is to ask the broker, whose empty answer looks like a lost one. The price is one command a person runs per account, and that a wrong one leaves that account alias unusable until something corrects it, since no entry is ever deleted. Nothing built corrects one yet, and `ithildin override`, which [#33](https://github.com/l3a0/ithildin-runtime/issues/33) holds, is the nearest planned. [#146](https://github.com/l3a0/ithildin-runtime/issues/146) writes a backtest's, and [#11](https://github.com/l3a0/ithildin-runtime/issues/11) builds the command.

##### What the checks on an entry hold

Each entry that names an order is checked against the entries before it, at `record` and again at every replay, and halts naming the entry where one of these fails.

1. A `decision`'s orders each carry the stamp of that decision, of their own strategy and of their place in the plan, and none is of a strategy it names as off. Each decision time has one `decision` entry. Its `read` is an earlier `read` entry, and its `synced` any earlier entry.
2. An `intent`'s order equals the one its `decision`, `close` or suite run's entry plans.
3. A `verdict`'s `book` is the entry before it. Its `close_entry` is the `close` that plans its order, and `None` for any other order.
4. A `close` names its strategy's newest `outside_fill`, whose source is the broker and which no switch-on follows. Its `read` is a `read` entry of its own decision after that fill, and its `synced` is that entry or a later one. Its orders are its own strategy's alone, at most one for each instrument, with the stamp a decision's orders carry. Each decision has at most one `close` for a strategy, and never both that and an order of the strategy in its `decision` entry.
5. An `ack`'s broker's order id is no other order's.
6. A `fill` names an earlier `read` entry and the broker's id of an acknowledged or part-filled order, in that order's instrument and on its side, under its client order id where the fill carries one, and takes its filled total no further than its quantity.
7. An `expired`'s filled total equals the order's fills.
8. An order moves only as [The life of an order](06-runtime.md#the-life-of-an-order) draws. `journal/orders.py` holds the one table of those moves, and a pair it does not hold halts naming the entry, the order and its state.
9. An `abandoned` of an order that is `Sending` comes from the writer of its `sending`. No other process can know that nothing left, and after it the order is out of the book.

##### A position's initial risk comes from the journal alone

The order and fill record cannot be recaptured, and every reader of a result measures it against the risk it took, so the journal alone must be enough to rebuild that risk. [A result is measured against the risk it took](../design.md#a-result-is-measured-against-the-risk-it-took-and-size-answers-to-what-the-owner-can-bear) defines a position's initial risk as the largest worst loss journaled on an order the gate passed and the platform sent or holds in doubt, from the order that takes the position off flat to the first point where every leg is flat by the derived position and no order is working or in doubt. `journal/initial_risk.py` holds the one calculation of it.

Here a strategy is flat when the book holds no share of it and it has no order `Sending`, `InDoubt`, `Acknowledged` or `PartlyFilled`. An `Intended` or `Approved` order has no `sending`, so nothing of it can have left, and it keeps no position open. `positions(journal)` reads an account's journal in these steps.

1. It folds the entries from the first with the journal's own fold, and reads each strategy's legs from the book each view gives, as the gate does. An entry the fold refuses halts the read with the fold's reason.
2. It keeps each approving verdict's worst loss under its order's client order id.
3. A `sending` entry of an order of a flat strategy opens a position, and every `sending` entry inside a position counts that order with its verdict's worst loss. An order counts whatever came after its sending, so one the broker rejected, one abandoned by the writer of its sending, one that expired unfilled, one still in doubt and one given up as `Lost` all count, and one refused or abandoned before its sending never does. Only a fill moves a strategy's shares, and a fill follows a `sending`, so an order opens a position no other way. An `outside_fill` of a flat strategy opens one too, with no order counted at its start, as [How a confirmed fill enters the book](#how-a-confirmed-fill-enters-the-book) says.
4. After each entry, a position whose strategy is flat closes at that entry. One still open at the journal's end has no closing entry.
5. At the end it reads the newest view's book, which halts on a journal with no entry, a fill in dispute that no `clear` has released, or anything kept as unmatched that nothing has released or brought in, and on an `outside_fill` the owner's record does not confirm. The read halts there rather than give a position that could close where the record does not say it did.

Two things bear on that last halt.

1. A report that reads it still completes, shows the figures this read gives as missing and alerts the owner, as [A result is measured against the risk it took](../design.md#a-result-is-measured-against-the-risk-it-took-and-size-answers-to-what-the-owner-can-bear) says of a figure that cannot be computed. [#48](https://github.com/l3a0/ithildin-runtime/issues/48) asks the same of the daily report in its item 6.
2. An unmatched entry or a fill in dispute that a `clear` journaled after it released stops halting the read, because it folds from a view that carries the newest view's release test answers.

While a strategy with a position open holds no share, the read looks at its orders that have not ended, and one in a state outside the two unsent and four sent ones above halts it. The sent states are the order table's open states less its unsent ones, so a state a release adds to either set is read as that set is. What catches a new state is a test that writes out the unsent, sent and ended states and checks that together they are every state, so a state a release adds anywhere fails it until this read is told what the state is.

Initial risk is the largest figure a position counted, and missing where any one is not finite and positive, or where an `outside_fill` opened the position, because no gate judged a worst loss for it. An `outside_fill` inside an open position changes no figure counted. Either way the fill's cash is in the position's result. `core.Verdict` refuses an approval with no finite worst loss and an adding approval at or below zero, so only an approval that reduces can carry such a figure. A verdict entry written by hand with either figure `core.Verdict` refuses halts the read, because the fold cannot read it as a verdict. The figure below is a C4 code diagram of what the read gives.

```mermaid
classDiagram
    direction LR

    class Position {
        +str account
        +str strategy
        +int opened
        +int or None closed
        +tuple~Counted~ counted
        +bool opened_outside
        +Decimal or None initial_risk
    }
    class Counted {
        +str client_order_id
        +int sent
        +Decimal worst_loss
    }
    Position "1" o-- "0..*" Counted
```

`opened` is the number of the `sending` or `outside_fill` entry that opened the position, `opened_outside` says which of the two, and `closed` that of the entry after which it was flat, or `None` while it is open. `counted` holds each order in the order it was sent, so a report can name the order behind a missing figure. `initial_risk` is a property, which is `None` where the figure is missing.

#### The cost model writes a schedule rather than answering calls

Portfolio construction needs the cost of each trade it considers. Each module is a process of its own, so a call to the cost model per candidate trade would cross a process boundary every time. Instead each strategy's cost stage, `cost/<strategy>`, writes one `CostSchedule` per decision, and portfolio construction can work out each trade's cost from it by calling `estimate` in its own process. No rule weighs a cost in slice 1, so portfolio construction reads the schedule and calls no `estimate` yet.

##### What a schedule holds

A schedule maps each instrument the strategy trades to a list of terms. Each `CostTerm` holds one figure's parts and where they came from.

**Table:** What a `CostTerm` holds

| Field | What it holds |
| --- | --- |
| `kind` | `charge`, for a commission or a fee the broker books, or `gap`, for the estimate of the gap from the quote's midpoint to the fill. The two stay apart, as the commission line in [A fill is measured from the decision](../design.md#a-fill-is-measured-from-the-decision-and-a-position-depends-on-a-market-it-does-not-control) asks |
| `side` | `both`, or `sell` for a fee charged on sales alone |
| `fixed` | The cost of one trade, however large |
| `per_share` | The cost of each share |
| `per_dollar` | The cost of each dollar traded, such as 0.0000206 for the SEC's fee of $20.60 per million dollars sold, in force from 2026-04-04 ([advisory 2026-2](https://www.sec.gov/rules-regulations/fee-rate-advisories/2026-2)) |
| `source` | A dated published text, `Assumed` and how the figure was worked out, or `placeholder:` and the reason there is neither |

##### How a trade's cost is worked out

`estimate(instrument, qty, price, kind)` reads a quantity that is negative for a sale, and the price the caller sizes the trade at. It sums `fixed`, plus `per_share` times the shares, plus `per_dollar` times the shares times the price, over each term of that kind that applies to the trade's side. With no kind named, it sums both kinds. Zero shares cost zero. The model reads no quote.

##### Where the figures come from

Each strategy's terms are the `[cost]` section of its tracked file, so they are the same in backtest, shadow, paper and live, and the schedule's header names them by its `release` and `config_hashes`. That pair is the cost model's version. No simulated fill calibrates a term.

`chan_bollinger.toml` holds the fees its live broker, Alpaca, passes on, at the rates published by 2026-12-26 for January 2027, and a gap. The rates change on their own dates, and a changed term closes a sample. The consolidated audit trail's plan expects a new rate in place of one of its three for the second half of 2027. The SEC resets its rate for each fiscal year, and none was found for fiscal 2027. So a sample still open in July 2027, or sooner for the SEC's, could outlive a term. The strategy is retired and opens no sample, so these stay the terms its one test on later years charged. Alpaca's own schedule still shows the audit trail's rates of 2026.

The gap is assumed. The strategy's orders fill in the closing auction, and no fill of one has been recorded. So half the quoted spread at close−20 stands in for it, averaged over the recorded sessions whose quotes a decision accepts, which `runtime.quoted_spread` works out ([Work out a strategy's gap terms](../what-a-person-runs.md#work-out-a-strategys-gap-terms)). The figure is exploratory. An auction crosses no quoted spread, so it is more likely too high than too low, and the market's own move over the last 20 minutes is in no term.

Four costs stay out of the terms.

1. **Holding the position overnight.** Alpaca's [fee schedule](https://files.alpaca.markets/disclosures/library/BrokFeeSched.pdf), revised 2026-12-11, charges no borrow or locate fee on a security it lists as easy to borrow. On any other it charges a locate fee per share and a borrow fee that varies by the day, and on a margin loan 6.75% a year. Whether either leg is easy to borrow, whether the account would borrow cash, what its short proceeds earn and what a distribution costs are unknown, not zero. [A backtest quoted as evidence states each one](../design.md#a-fill-is-measured-from-the-decision-and-a-position-depends-on-a-market-it-does-not-control).
2. **Rounding.** Alpaca adds up each of the three fees over the account's day and rounds each total up to a cent, so a day of trading costs up to three cents more than the terms say.
3. **The cap on FINRA's fee.** FINRA charges at most $9.79 a trade, which only a sale above 50,205 shares reaches.
4. **What an order moves the auction's price by.** No fill has measured it.

A cost nobody wrote never reads as free. The cost stage halts, naming the strategy and the instrument, on a missing section, an instrument with no terms, one with no term of a kind that covers both sides, a term with a field missing, a negative figure, and a kind, a side or a source it cannot use. `cost/model.py` holds the whole list. A cost of zero is written as a term whose figures are zero. `estimate` halts too, on a trade in an instrument with no term of the kind asked for, or with either kind's term missing where none is named, on a price that is not above zero and on a quantity that is not finite. A test reads every tracked file's section, so a bad one fails CI before any run.

The price is that each strategy states the broker's fees in its own file, so a changed fee is an edit to every strategy's file and nothing alerts when a published fee lapses. A term also carries one figure for every date, so a backtest over dates with another fee charges today's.

##### A strategy's daily result comes from one function

Three readers need the same number, what a strategy made each session after costs. The [check that retires a strategy](06-runtime.md#the-retiring-check) reads it each day, the research behind a registered sample on past data, and the sample's verdict at the end. Three separate calculations could judge a sample by a figure its limits were never set on. So `core/results.py` holds the one calculation, and [the version of a strategy's decision path](../design.md#a-strategy-is-judged-over-a-sample-and-runs-unchanged-through-it) covers it, so a change to its code closes an open sample. The research calls it from `research/`, which no release ships, and the supervisor calls it for the check. The verdict is not built yet. Its `strategy_result` takes five inputs.

1. The strategy's own fills.
2. A price, called a mark, for each instrument held after each session's fills.
3. The strategy's cost schedule. The supervisor, monitoring and a backtest may not import the cost model, so a caller in `runtime` reads the schedule and hands it in. A caller can also name a session another schedule takes over on. A backtest on prices adjusted for a split does, because before the split one share in the file stands for another count of real ones, and a cost per share is charged on the real ones.
4. The shares the strategy's book holds after the last fill, which show a fill left out.
5. The broker's own records over the same span.

It gives one result for each session, one for each position, and what the broker booked by itself, for each kind of record. The figure below is a C4 code diagram of what it gives.

```mermaid
classDiagram
    direction LR

    class StrategyResult {
        +tuple~DayResult~ days
        +tuple~PositionResult~ positions
        +Mapping~RecordKind, Decimal~ booked
    }
    class DayResult {
        +date session
        +Decimal before_cost
        +Decimal net
        +Decimal total
        +Decimal fall
    }
    class PositionResult {
        +date opened
        +date or None closed
        +Decimal before_cost
        +Decimal cost
        +Decimal net
        +WonOrLost or None came_to
    }
    StrategyResult "1" o-- "1..*" DayResult
    StrategyResult "1" o-- "0..*" PositionResult
```

`total` adds up every `net` so far, and `fall` is how far `total` stands below the highest it has been, counting the zero it started from. A position's `net` is its `before_cost` less its `cost`, and `came_to` says whether it won, lost or came out even. While a position is open, `closed` and `came_to` are `None`.

A session in which the strategy holds nothing and trades nothing has a result of zero. The function sees no decisions, so such a session gives the same zero when its decision did not run. The reader has to know which sessions those are. A search, for one, leaves them missing, as [A result counts its positions](../design.md#a-result-counts-its-positions-and-keeps-every-trials-returns-a-spread-earns-only-from-its-legs-a-fitted-value-is-tested-where-its-answer-is-known-and-a-model-is-never-scored-on-what-it-trained-on) asks.

**Which price marks a session.** The caller picks it. A sample's registered measure marks at each session's official close, because past data holds only that price. The retiring check marks at the session's last decision, the only marks stored by the time it runs, and at the official close for a session whose mark was refused. The two differ within a day and agree over a whole position, because a closed position is worth the cash its fills moved.

A `charge` term is a commission or fee the broker books. A `gap` term estimates the distance from the quote's midpoint to the fill.

**Table:** What each trade is charged

| Trade | `charge` terms | `gap` terms | Why |
| --- | --- | --- | --- |
| A broker's own fill, as on paper | yes | no | Its price already holds the gap from the midpoint |
| A simulated fill at the ask or the bid | yes | no | Its price holds the gap too |
| A simulated fill at a close | yes | yes | It is priced at the close itself, with no gap |
| The trade that would close a position still open | yes | yes | It is priced at the mark |

An order is one trade however many fills it takes, so a term's `fixed` part is charged on its first fill alone. On paper the gap is inside `before_cost`, and at a simulated close it is inside the costs, so only the figures after costs compare a paper run with a backtest.

**What an open position costs.** Each session charges an open position what closing it at that session's marks would cost. So the total always stands where it would if the position closed there, and the estimate comes off once the real closing fills are charged. The price is that the session a position opens carries the cost of both its trades.

**When a position opens and closes.** A position runs from flat to flat, whatever its count of fills, orders or legs. An order that has begun to fill and has a fill still to come keeps its position open. A position that closes at exactly zero counts as a position, and as neither a win nor a loss.

These bounds serve fills with no journal beside them. A reader that holds the journal takes a position's bounds from [the journal's own calculation](#a-positions-initial-risk-comes-from-the-journal-alone) instead. The journal also holds each order sent and not filled, which no list of fills shows, so the two can differ.

- The journal keeps a position open while an order is still working or in doubt. Say one decision sells all of one instrument and buys another, and the sale fills first. The fills then show two positions, and the journal one.
- The journal opens a position when its first order is sent, so an opening order that never fills gives a position there and none here.

On [the backtest that reproduces a replicated strategy](10-quality.md), the journal and the fills give the same 77 positions.

**What the broker booked by itself.** A broker's fee, interest or dividend record names no order and no strategy, so it is part of no result. `booked` holds the account's total of each kind over the span, without the owner's own deposits and withdrawals. A record counts on its date in UTC, so one dated on the weekend between two spans is in neither. Two things follow.

1. The results hold each `charge` term's estimate of a fee, so adding the booked fee as well counts that estimate twice. Whatever the broker booked above the estimate, or for a fee no term covers, is a cost the results lack.
2. The results hold no interest, borrow fee or dividend. A strategy that is short or borrows can lose more than its result and its fall show.

**What halts it.** A held instrument with no mark, fills that do not come to the book's shares, and a trade with no cost term each halt, naming what is missing. So does a fill or a broker's record it cannot use, such as one outside the span or one listed twice. A session with no mark halts every later span that holds it too, until the caller has a mark for it.

**What it cannot see.** The fills and the book's shares both come from the journal, so three faults pass without a halt.

1. A fill the journal keeps as unmatched is in neither of them.
2. A fill whose price is in dispute keeps the first price it came with.
3. A buy and a sale that cancel out and are both left out change no shares.

Before a caller reads a result, it must check for the first two. It must also check that each mark is of its own session, and that the span's last session has happened.

**The Sharpe ratio.** `sharpe_ratio` reads the daily results over the strategy's stated gross, the dollars its registration names, as simple returns. It scales by 252 sessions a year and divides by the standard deviation with the n − 1 divisor. It subtracts an interest rate of zero, because the results hold no interest earned or paid, and the ratio carries that rate beside it. Its standard error is Lo's for the ratio (["The Statistics of Sharpe Ratios"](https://doi.org/10.2469/faj.v58.n4.2453), 2002), widened or narrowed by how far each day's effect on the ratio repeats the effect of the day before. A ratio can still read better than it is in four ways.

1. The error assumes that repeat fades from day to day at one rate, so it misses a dependence that lasts longer.
2. The error runs small for a strategy that holds a position in few of its sessions.
3. Scaling to a year is right only where days do not depend on each other, so good days that follow good days raise the ratio.
4. The results hold no interest or borrow fee, and no dividend a short owes, which flatters a strategy that borrows or is short. The interest rate is zero, which flatters one that holds a position with the account's own cash.

So a claim of significance still needs a null built in blocks, as [A result is read against the luck that could have produced it](../design.md#a-result-is-read-against-the-luck-that-could-have-produced-it) asks. The stated gross covers every session, so a reader whose strategy changed size must scale each session's result first.

#### How a target is sized

Portfolio construction turns each strategy's forecast into a target portfolio, the shares the strategy should hold after the decision. With one basket per strategy, equal risk weight comes down to one number, how many baskets to hold. One stage named `portfolio` does this for the whole deployment, and it sizes each strategy's target as if the account held nothing else. So the target reads no position, open order, cash, profit or account value, except through the limits. It is absolute, and the order manager and the gate count what is held and sent.

##### What the portfolio stage reads and stores

It reads the result of every stage below before it opens any file, in this order.

**Table:** Each file the portfolio stage reads

| File | Stored by | What portfolio construction takes from it |
| --- | --- | --- |
| `snapshot.json` | Data | Each leg's price |
| `book.json`, `valuation.json` and `caps.json` | Execution's recover stage | Which instruments each strategy holds or has an order in, the session V was valued at, and the stress move and the share step |
| `constraints.json` | Risk | Each strategy's limits, one `Constraints` per strategy |
| `forecast.json` | Each strategy's alpha stage | The basket and its direction |
| `schedule.json` | Each strategy's cost stage | Nothing yet. A strategy with no readable schedule halts, and no estimate is weighed, because no rule weighs a cost yet |

Each result must carry the configuration hashes the stage table gives its stage. Storage compares a file only with the result that lists it. So without that check a backtest rerun into one folder after G moved would size an older file's forecast with the newer G.

The stage stores two files, each with one entry per strategy, and computes both before it stores either.

1. `target.json` holds the `TargetPortfolio`. A flat forecast gives an explicit zero for each leg.
2. `sizing.json` holds the `Sizing`, the record of how the target came out that size. `wanted` is each leg's shares before any limit. `cut` names each limit that alone would make the target smaller, before rounding. Neither says whether the check after rounding sent every leg toward zero, which the target and the limits show.

##### How many baskets are held

A position of either direction is sized to G gross dollars, the one key of the `[portfolio]` section of the strategy's tracked file, `gross`. A basket's gross is the sum of its legs' dollars, each leg's shares times its mark, as a size. The mark is the price `core.mark` gives, the one the gate reads.

1. **G asks for a number of baskets**, G over one basket's gross.
2. **Three limits each bound that number.** Each of the two dollar limits is first divided by one plus the stress move, as [Why a dollar limit is read less room](#why-a-dollar-limit-is-read-less-room-for-one-stress-move) says. `max_position` bounds each leg's shares. `max_gross` bounds the legs' dollars. `max_net` bounds the larger of the long legs' dollars and the short legs' dollars, because the gate counts each leg with the other unfilled.
3. **The smallest of the four is taken**, so every leg shrinks together and the hedge between them holds.
4. **Each leg is rounded to the nearest step** of the account's share step, and a leg exactly half a step from two counts goes to the one nearer zero. Each share count is one division of exact products toward zero, whose remainder decides whether the count goes up a step, so a target that sits exactly on a limit or a step is kept.
5. **The rounded target is checked against each limit of step 2**: each leg's `max_position`, the legs' dollars against `max_gross`, and each side's dollars against `max_net`, both dollar limits read less room. Where it passes one, every leg is rounded toward zero instead. That target fits every limit, because the target before rounding does.
6. **A flat forecast is an explicit zero for every leg, and a held direction that comes to zero shares in every leg halts**, naming G and each limit that cut it. A zero there would sell the book because G is smaller than half a share, a price is wrong or V reads low.

The figure below is a C4 code diagram, of a forecast that holds a direction.

```mermaid
flowchart TB
    g["G over one basket's gross"] --> least["Take the smallest<br/>number of baskets"]
    pos["max_position over<br/>each leg's shares<br/>in one basket"] --> least
    gross["max_gross less room<br/>over one basket's gross"] --> least
    net["max_net less room<br/>over the larger of one<br/>basket's long dollars<br/>and its short dollars"] --> least
    least --> round["Round each leg's shares<br/>to the nearest step<br/>of the account's share step"]
    round --> fits{"Does the rounded target<br/>fit every limit,<br/>less room for the dollars?"}
    fits -- "Yes" --> any{"Does any leg have shares?"}
    fits -- "No" --> down["Round every leg<br/>toward zero instead"]
    down --> any
    any -- "Yes" --> store["Store the target,<br/>what G asked for and<br/>each limit that cut it"]
    any -- "No" --> halt["Halt, naming G and<br/>each limit that cut it"]
```

Take a basket of one share of USO against 0.4 of GLD short, with USO at $50, GLD at $100 and a G of $900. These figures are made up. One basket's gross is 50 + 40 = 90 dollars, so G asks for 10 baskets, which is 10 USO long and 4 GLD short. At a stress move of 0.25 a `max_net` of $500 is read as 500 ÷ 1.25 = 400 dollars. USO's side is the larger at 50 dollars a basket, so that limit allows 8 baskets, and the target is 8 USO and, with 3.2 rounded to the nearest share, 3 GLD short. At a `max_net` of $550, read as 440 dollars, the limit allows 8.8 baskets, and the nearest shares are 9 USO and 4 GLD. 9 USO is 450 dollars, past 440, so every leg goes toward zero instead, to 8 USO and 3 GLD.

One leg can round to zero beside one that does not, and that target stands. So step 6 halts only where every leg comes to less than half a step, or less than one step where step 5 sent every leg toward zero, cut by a limit or not. A target cut to less than what is held asks for a smaller position, and the gate decides each of its orders, as [Which orders go out past a limit](#which-orders-go-out-past-a-limit) says. Monitoring pages such a cut from the target, the sizing record, the book and the share step, whatever the gate decides, under the row that starts "A limit cut a target" in [Alarms on the order path](../halts-and-drills.md#alarms-on-the-order-path). The price is a hedge that is off by up to half a share of each leg, and by up to one share where step 5 rounds toward zero, a gross that can pass G by up to half a share of each leg, and that a limit lowered below a held position moves it only as far as the gate lets each order out. At G = $9,936 and the closes of 2026-10-28, GLD at $373.51 and USO at $166.57, half a share of GLD is 1.9% of G.

##### Why a dollar limit is read less room for one stress move

A dollar limit is read as the limit over one plus the stress move, with the stress move [the hold leaves](#how-the-caps-are-held-to-the-stress-moves-record). Cut exactly to a net cap, a pair the market then moves can be let in and not out: closing one leg widens net, and the gate refuses an order past the cap that widens it. With room, a pair resized at a decision still fits a limit that has not moved after a stress move against either leg, so neither `max_net` nor `max_gross` stops both legs leaving.

Room covers no more than that. An exit is still refused on a day the loss stop is past, which a stress move can bring, and where it is larger than `max_order_qty`. The net cap falls with V, so a full stress move against a lone leg can still leave the pair a little over it. A position the gate stops from resizing drifts for longer than two sessions. `max_position` counts shares and needs no room. The price is a target about a quarter under the limit, at the exploratory stress move of 34.7%, wherever a dollar limit binds.

The gate refuses and nothing here predicts it. A refused flip, straight from one side to the other, keeps the opposite position and is asked again at each decision until the forecast goes flat or the limit moves.

##### The step a share count moves in

`share_step` in the hard caps blob is the step a share count moves in on that account. It is the broker's rule for the account rather than a limit. Alpaca takes a fractional order only for the day, never at the closing auction, and takes no fractional short sale ([fractional trading](https://docs.alpaca.markets/docs/fractional-trading), [orders](https://docs.alpaca.markets/docs/orders-at-alpaca), read 2026-11-24). So paper's market-on-close legs are whole shares and its step is 1.

Test 1's account alone is written 0.000000001, because whole shares miss the replication's pinned return, as a test pins at a G of $10,000. Every other account, a backtest's and test 2's included, is written the step of the account it stands for, so nothing else sizes in a way paper never runs. The price is that one backtest account moves in a step no broker account does.

##### What halts the portfolio stage

A halt in any input is passed on, the first in the order the stage reads them. Every other halt the handler meets is the stage's own result, whose header names each result and file it had read and storage had accepted. The stage halts on each of these, the first it meets deciding, and all but the tenth and eleventh hold for a flat forecast too.

1. An input with no result, one storage refuses, or one that carries another configuration than the stage table's.
2. A result that lists a file other than once, a file storage refuses, a file with another number of entries than one, or for `constraints.json` other than one per strategy, and a snapshot of another decision. A file that carries the "trade nothing" mark has no entries, so it halts here: `TargetPortfolio` has no form for holding every position.
3. A `[portfolio]` section that is absent or holds anything but a `gross` above zero at four places or fewer.
4. A book that holds shares or an open order under a name the deployment does not run. Sized alone, two strategies' legs can net on the account, and then be let in and not out.
5. A forecast of another strategy, or a basket whose instruments are not exactly the strategy's.
6. An instrument the strategy holds shares of, or has an open order in, that the forecast does not name, because a target of zero there would sell a position nobody forecast.
7. A leg that is not a finite number, or a basket whose legs are all zero.
8. A V or a stress move the gate would refuse, limits or caps `core.tighten` refuses, caps [the stress records do not hold](#how-the-caps-are-held-to-the-stress-moves-record), a share step of another form than the ten, and a leg no limit names.
9. A leg `core.mark` cannot price, its quote judged at the decision time.
10. A share count, of the target or before any limit, too large for a record to hold.
11. A held direction sized to zero shares in every leg.
12. A write storage refuses, such as a target already stored with other bytes.

Risk's stage halts on two strategies in one deployment, so a target for each of two shows the files' form alone. [Strategies, schedules and decisions](../design.md#strategies-schedules-and-decisions) says what is proposed to lift that halt.

#### Every type that crosses between workers has a file form

##### How a type travels

Every type that crosses between workers has a file form, `AccountRead` and `SendOutcome` included. Each travels as an output file that begins with a `BlobHeader`, naming its inputs by key and SHA-256, and that its component's `DecisionResult` lists. A test writes each one and reads it back unchanged. A deterministic component's format is canonical, so the same inputs give the same bytes, as [File formats and keys](08-crosscutting-concepts.md#file-formats-and-keys) defines. Prices and quantities cross between workers as decimals, never floats, for the same reason.

##### How a halt crosses a worker's edge

`Halt` stays an exception inside a worker. At the worker's edge it becomes a `DecisionResult` that holds a `HaltRecord`.

**Table:** What a `HaltRecord` holds about where the halt came from

| Field | What it holds |
| --- | --- |
| `cause` | The halt the worker met, when it is passing one on, named by that stage's result key. Empty when the worker found the problem itself, apart from data's stage, which names its stored snapshot there on a halt of its own. Monitoring reads a `cause` as passed on only when it names another stage's result key, and pages every other halt |
| `found_outputs` | Each output file stored under the decision's prefix when the halt was written, a capturing stage's stored capture included |
| `unstored` | Each capture the process still held that is not stored, for any reason, such as S3 not answering or its key holding other bytes, by the key it was trying and its SHA-256. A `clear` of the halt is refused until each is stored or journaled as lost, as [A write S3 refuses or does not answer](../design.md#rule-1-a-write-s3-refuses-or-does-not-answer) says |

The supervisor writes the same record for a worker that failed, naming its restart records. The host's stop handler and the restarted worker write those records, as [Each blob names what made it](../design.md#rule-5-each-blob-names-what-made-it) says.

##### What a plan, a journal entry and a lease hold

- `Plan` holds the run's decisions, each with its time and the strategies deciding at it. One function in `core` builds it from the schedules and the trading calendar.
- `JournalEntry` is the one numbered record of what the platform did, chained to the entry before it.
- `Lease` names its holder down to the handler, and when it expires, and leaves those `null` while the lease is free. It carries `status` only on a plan's lease, where it holds the run's status, so an account's lease leaves it `null`. `count` rises by one on every rewrite, so no two writes hold the same bytes and S3's tag never repeats. `owed` is set only on an account's lease, from a take of an expired lease at a tag the taker's process did not keep or a person's clear until the takeover's entry is journaled, so a release in between leaves the takeover owed. `owed_from` and `owed_expired` name the holder the takeover is owed from and when its lease ran out, kept across that release and through a later taker that holds the lease with the takeover still owed, and are `null` after a person's clear.

##### How the storage port rewrites a blob

`BlobStore` is the storage port, S3 in shadow, paper and live and a memory-backed folder in a backtest, and one contract test suite runs against both. A case in it writes, through `create` and through `replace_if_match`, bytes whose SHA-256 differs from the one sent, and both adapters refuse it. The emulator the S3 adapter's run uses does not check the SHA-256, so botocore's stubbed answer of S3's refusal shows the adapter's side there, and the suite's run against the test bucket on each push to `main` checks that S3 refuses it, as [How CI runs them](10-quality.md#how-ci-runs-them) says. `create` returns the stored blob's tag and `head` its stored time. `replace_if_match` rewrites a blob only while it still carries the tag it names, and returns the new tag. That is how a lease is taken, renewed, released and taken over, and it is the one rewrite the port allows. So a lease can be rewritten only on a tag.

**Table:** Which tag each rewrite of a lease names

| The rewrite | The tag it names |
| --- | --- |
| A first use's create | None. It is create-only, on a journal with no `sending` and no `cancel` |
| A take | The one it read |
| A clear | The one it read |
| A renewal | The one its holder's own last write returned |
| The rewrite that clears `owed` after a takeover's entry | The one its holder's own last write returned |
| A release | The one its holder's own last write returned |

No worker deletes through the port. Its `delete_if_match`, which S3 checks with `If-Match`, is for the `ithildin` tool alone, and `tests/test_ithildin.py` fails any other module under `src` that calls it. The tool's `stop clear` deletes a fired loss stop's blob through it, its `switch clear` deletes a switch the same way where the entry it clears is the last, and otherwise rewrites the switch without that entry, and its `strategy on` deletes an off switch. [#11](https://github.com/l3a0/ithildin-runtime/issues/11) names who may delete each on live. `Journal` writes through `BlobStore` too, for the account the broker adapter names, so the `journal` package has no storage port of its own.

## Package layout and the import rule

No worker module imports another worker module. Each imports only the shared code below it, `core` and, for the modules that write the journal, `journal`, and only `runtime` puts the modules together, so no module can reach a sibling's code or choose its own mode.

### Which module may import which

The figure below is a C4 component diagram.

```mermaid
flowchart TB
    core["ithildinruntime.core<br/>the code every module shares"]
    journal["ithildinruntime.journal<br/>the journal's writer and reader,<br/>and the book its entries replay to"]
    adapters["adapters<br/>S3 and folder stores and buckets,<br/>SQS and named-pipe queues, two clocks,<br/>the time servers' sampler, the alerts<br/>and the reader of the VM's load"]
    data["data"]
    alpha["alpha"]
    risk["risk"]
    cost["cost"]
    portfolio["portfolio"]
    execution["execution<br/>order manager, order path"]
    brokers["execution.brokers<br/>simulated, Alpaca through its SDK"]
    monitoring["monitoring"]
    runtime["runtime<br/>worker entry points, modes"]
    loop["runtime.loop<br/>the receive loop and the stage table"]
    supervisor["runtime.supervisor<br/>the supervisor"]
    tool["runtime.ithildin<br/>the ithildin tool"]
    opening["runtime.opening<br/>opens a simulated account"]

    data --> core
    alpha --> core
    risk --> core
    cost --> core
    portfolio --> core
    execution --> core
    monitoring --> core
    brokers --> core
    adapters --> core
    journal --> core
    execution --> journal
    monitoring --> journal
    runtime --> core
    runtime --> adapters
    runtime --> data
    runtime --> alpha
    runtime --> risk
    runtime --> cost
    runtime --> portfolio
    runtime --> execution
    runtime --> brokers
    runtime --> monitoring
    runtime --> loop
    runtime --> supervisor
    loop --> core
    supervisor --> core
    supervisor --> journal
    supervisor --> adapters
    supervisor --> loop
    tool --> core
    tool --> adapters
    tool --> journal
    tool --> opening
    opening --> core
    opening --> adapters
    opening --> execution
    opening --> brokers
```

An arrow means "may import". The diagram draws four rules.

1. **No worker module imports another worker module.** The workers are data, alpha, risk, cost, portfolio, execution and monitoring. The code they share sits below them, in two packages, so no worker needs a sibling's code.
   1. `core`, which every module may import.
   2. `journal`, which holds `Journal` and imports only `core`. Only execution, monitoring, the supervisor and the `ithildin` tool may import it, and [The journal](08-crosscutting-concepts.md#the-journal) lists the writers that append to the journal. Execution's `Account` builds the `Journal` its order paths share, and monitoring's `ReportStage` one for each daily report, each from the `BlobStore` and the account it is handed. No code outside the four importers constructs one.

   `adapters`, `execution.brokers` and `runtime.loop` import nothing from `ithildinruntime` but `core`.

   These live in `core`:

   - the types that cross modules, such as `Forecast`, `Constraints` and `TargetPortfolio`;
   - the `Halt` exception, and `Stopped`, which ends a handler's wait on the clock, or the send stage's wait on a live runner's claim or on the lease a takeover needs, when its loop is asked to stop, and `Overdue`, which ends a kept handler's run that holds work past its deadline, or that met a fault before it waits on a lease another holds, so the loop pages each late piece apart and the fault beside them;
   - every `Protocol`, including `RiskGate`;
   - the storage contract every worker uses:
     - the `BlobStore` port, writing a blob S3 refuses to replace, and the refusals every store gives;
     - `Storage`, which applies the rule for each `StageKind`, holds each capture S3 will not store, and runs the reader's checks on an `OutputFile`;
     - the blob header;
     - the decision result and its halt;
     - the plan;
     - the queue port;
     - the one codec and key builders that [File formats and keys](08-crosscutting-concepts.md#file-formats-and-keys) describes;
   - the calendar function, the lookups of the session a decision belongs to and of the one before it, and the plan builder, which read the trading sessions from a committed data file rather than a calendar library, as [Which clock a schedule follows](08-crosscutting-concepts.md#which-clock-a-schedule-follows-and-how-it-becomes-utc) says;
   - `require_utc`, the check that a time is UTC;
   - `read_kill_switch`, the one read of an account's kill switch, because the kill switch's pass and the supervisor's page for an unsettled cancel read a pull by one rule, any answer but no such blob reading as pulled;
   - `CANCEL_LIMIT`, `cancel_cutoff` and `cancel_deadline`, the one deadline of a cancel left pending, because the supervisor's halt on an unsettled cancel and the kill switch's page on a late cancel fire at it together;
   - `pair_step`, `leg_name` and `pulled_step`, the person's step at the broker for one strategy's pair, how it names a leg, and the step under a pulled kill switch, which the kill switch's page on a late cancel gives too, because the send stage's page and the supervisor's page for an unsettled cancel give the same step, apart from a kill switch the supervisor, or a takeover of a dead send stage for a leg whose cancel has no answer, finds pulled or cannot read, where its step is to cancel every order still open;
   - the names of data's stage and its snapshot, of the alpha and cost components and their output files, of the risk stage and its constraints, of execution's recover stage, its capture and the three files risk and portfolio construction read, of the portfolio stage and its two files, of the daily interval and of a price kind no source states, so a stage that reads them imports no other worker's module;
   - `StageRun` and `StageDecision`, the steps a model's stage takes to read another stage's result, hold it to the stage table's configuration hashes, read the files it lists, write its own files under one header, and turn a halt into its result. A capturing stage also stores a capture before it judges it, and goes on from its own stored files in a second attempt. A stage may read what a stage stored for an earlier decision of the run, and never for a later one, which a replay of this decision would not copy;
   - `parse_caps`, `check_constraints`, `require_current` and `tighten`, which read the hard caps blob, the share step included, check each field of a strategy's limits, refuse a V or a stress move a decision may not use, and take the tighter of each limit and its cap, and the decimal arithmetic limits are compared in, which is exact or halts;
   - `moves`, `largest_move`, `stress_vintage` and `STRESS_WINDOW`, which measure the stress move, name the bars it read and give the two sessions it spans, the tracked stress records and their reader, and `hold_to_record`, which holds the caps to them, because the gate, the risk model and portfolio construction each call it;
   - `mark`, `exposure`, `classify`, `held`, `value_book`, `session_bar`, `worst_loss` and `fall_from_peak`, the one price, range, adding-or-reducing, list of what is held, valuation, bar of the session a valuation is of, loss under the stress move and fall from the peak, so the gate, the daily report, the risk model, portfolio construction and execution each count a book one way, and the alpha model's signal reads the price its position is sized at, `quote_faults`, `require_quote`, `readable_until` and `midpoint`, the one judge of a quote, the last moment one can be read and the price read of one, because data judges the quote the mark values at, and `series_of` and `unstated_fields`, which data reads too, because no worker may import another;
   - `strategy_result` and `sharpe_ratio`, the one calculation of what a strategy made each session after costs and of the ratio quoted from it, as [A strategy's daily result comes from one function](#a-strategys-daily-result-comes-from-one-function) says, because the supervisor, monitoring and a backtest may each import it and none may import another;
   - `clock_faults`, the one rule that halts on a reading of the machine's clock, with `CLOCK_BOUND`, which is also added to every quote's age, `SYNC_BOUND`, `ANSWER_BOUND` and `DRIFT_PPM`, because data, execution and monitoring each judge a clock;
   - `read_ahead`, which reads a log's blobs 16 at a time and hands them over in order, because the journal and the simulated account's log are both read from their start by it;
   - `read_bundle`, `build_bundle` and `StrategySource`, the reader and the builder of a strategy bundle and the one value that gives the image's strategies or a bundle's, and `run_time_import` with the rules on what a bundle's model may import and name, because every process that builds a table reads the bundle, the supervisor included, `ithildin bundle set` judges one with it, and `runtime/ithildin/running.py` reads one to say what an account runs, as [Where a strategy comes from](../design.md#where-a-strategy-comes-from) says;
   - `reconcile`, the one comparison of a book and the journal's records of its open orders with the broker's account.

   `core` holds ports and no adapter, so no module can build an S3 store or an SQS queue and choose its own mode.
2. **Only `runtime` imports the modules together.**
   - The command that [measures a stress move](#how-the-stress-move-is-measured) lives there, in `runtime.stress_move`, because it reads through `data` and `adapters`. So does `runtime.quoted_spread`, which works out a strategy's gap terms from recorded quotes ([Work out a strategy's gap terms](../what-a-person-runs.md#work-out-a-strategys-gap-terms)), and `runtime.quote_refusals`, which counts how often recorded quotes would be refused at a step of maximum ages and spreads, because both read through `data`'s sealed read and `core`'s judge of a quote. [Count how often quotes would be refused](../what-a-person-runs.md#count-how-often-quotes-would-be-refused) says how to run it. `runtime.given_bundle` gives those three commands the tracked files, or a folder that holds [a strategy this repository does not hold](../what-a-person-runs.md#measure-a-strategy-this-repository-does-not-hold). `runtime.save_answer` lives there too, which saves a fetched split answer once, locks it, copies it to S3 and lists it in `data/split_answers.csv`, because it writes through the folder and S3 adapters and reads `data`'s listing. [Fetch and save what a row is read from](../what-a-person-runs.md#fetch-and-save-what-a-row-is-read-from) says how to run it. So do `runtime.held_out_load`, the step that records a load of a held-out window and then hands its prices over, and `runtime.held_out`, the command that prints the windows, the reads known of them and the loads, because both read `data`'s list and the records through the S3 adapter. No worker imports either, which `tests/test_held_out.py` checks. [Hold out a window, and load one](../what-a-person-runs.md#hold-out-a-window-and-load-one) says how to run them. So does `runtime.key_read`, the drill that tries to read the broker key from every role but execution's, because it lists roles, asks IAM's policy simulator and reads through `adapters`, from the laptop under the owner's own login. [Drill reading the broker key](../what-a-person-runs.md#drill-reading-the-broker-key) says how to run it. So does `runtime.address_read`, step 5 of the push topic's drill, which asks IAM's policy simulator whether any role or user but the VM's may read the push or ping address, for the same reason. [Drill the push topic](../what-a-person-runs.md#drill-the-push-topic) says how to run it. So does `runtime.store_write`, the drill that asks IAM's policy simulator whether the protected stores' policy lets each writer through its journal writes and refuses the rest, for the same reason. [Drill writing the protected stores](../what-a-person-runs.md#drill-writing-the-protected-stores) says how to run it. So does `runtime.sealed_rows`, which stores the sealed rows of each quote a provisional snapshot used, beside the snapshot, as a `core.SealedRows`, because it reads marketlake through `data.sealed_rows` and writes through the S3 adapter, in the data worker's role. [Store the sealed rows of a session](../what-a-person-runs.md#store-the-sealed-rows-of-a-session) says how to run it.
   - Each worker's entry point lives there, in `runtime.entry`, and so does the one receive loop every worker runs. An entry point reads the machine's settings once, picks the adapters its environment's row in `runtime.deployment` names, and hands them to a core, `run_<worker>`, which CI starts with stand-ins. The execution worker's entry point hands the risk module's `RiskGate` to the order path.
   - The supervisor lives there too, in `runtime.supervisor`, and imports `core`, `journal`, `adapters` and the receive loop's module, `runtime.loop`, and nothing else. `runtime.loop` itself imports nothing from `ithildinruntime` but `core`, so the supervisor reaches no worker module through it. So `runtime.entry` builds the supervisor's table and adapters and hands them in. The supervisor runs no receive loop, because the loop refuses a component with no stage, and reads storage on its own tick instead.
   - The table that declares each stage's kind and inputs, and the function that generates the routes from it, live in `runtime.loop` beside the loop, because the supervisor reads the table too. Each worker's file declares its own stage's row, and `runtime.deployment` puts every row into one table for the strategies a deployment names, so every worker and the routes read the same one. `what_runs` there says which strategies those are, the image's or a bundle's, and `tests/test_what_runs.py` fails a caller that reads a deployment's strategies past it. The `Route` type and its key matcher live in `core`, because the folder adapter matches routes to deliver its events.
   - The supervisor starts no worker itself. The host's path unit starts each worker's unit once the supervisor writes the local release file. It writes nothing but these, which `core`'s storage contract and queue and the `journal` package cover, apart from that file:
     - the local release file, in memory-backed storage on its VM;
     - its start record, under the run, which names its machine's boot, so a later start tells a restart the host supervised from a machine that changed mid-session, which pages. It also names its VM's instance and, on a changed machine, whether an instance refresh launched it, so a later start counts the session's unplanned replacements, and the second holds every strategy;
     - the plan's lease, whose conditional writes carry the run's status;
     - the plan;
     - the journal entry for each lease it clears or takes over;
     - the journal entry for each capture lost when a worker's process died holding it, as [A write S3 refuses or does not answer](../design.md#rule-1-a-write-s3-refuses-or-does-not-answer) says;
     - its heartbeat;
     - the halts of workers that failed;
     - a halt of the run, with a halt for every decision left in the plan;
     - after a stop that left no clean-shutdown record, a halt in each strategy's halts folder and one `pause` journal entry, as `runtime/supervisor/hold.py` says;
     - where the run's halt cannot be stored, a halt in each strategy's halts folder that stands in for it, from which a later start of the same run stores the run's halt;
     - its outcome match records, under the run, and on a request with no recorded outcome a halt in that strategy's halts folder, as `runtime/supervisor/match.py` says;
     - what the retiring check finds, as `runtime/supervisor/retiring.py` says: a halt in the strategy's halts folder, the `sample_ended` entry and the sample's `ended.json`, and a `clear` of a retired strategy's halt once the first session of a newer registration's sample has come;
     - the run's stop;
     - once the stop is stored, outside a backtest, each of the journal's checkpoints that is due and not there, as [What a start reads from the journal's checkpoints](08-crosscutting-concepts.md#what-a-start-reads-from-the-journals-checkpoints) says.

     The one exception is its report to the session-ready check in CloudWatch, which goes through `adapters`.
   - Only the entry points read the plan's mode, and a module is handed only the decisions.
3. **Only `runtime` imports `execution.brokers`**, and only the execution worker's entry point builds a broker, which it hands to `OrderPath` alone. `runtime.opening` imports the simulated broker only to write an account's first call and to check which calls its log holds, and builds no broker.
4. **Only `runtime` imports `adapters`**, which holds the S3 and memory-backed folder stores, the S3 and folder read-only buckets, the SQS and named-pipe queues, the history and wall clocks, the sampler that asks the time servers, the alerts, which write an alarm line to the host's journal or post a page to the push topic, the reader of the VM's own memory and CPU, which monitoring's watch judges, the reader of a `SecureString` parameter, `SecretParameter`, which execution reads the broker key through, and the supervisor's report to the session-ready check in CloudWatch. So each of the outside libraries in the table below is imported in one module, apart from urllib3, which two hold.

   **Table:** The modules that import each of seven outside libraries

   | Library | The only modules that import it |
   | --- | --- |
   | boto3 | `adapters` |
   | marketlake's package, of which `data` imports only `lake.loader`, `lake.unsealed`, `lake.paths`, `lake.manifest`, `lake.actions` and `lake.config`, so it cannot read marketlake's bucket around the read-only port | `data` |
   | pyarrow, which marketlake's reader returns its rows in | `data` |
   | Alpaca's SDK | `execution.brokers` |
   | requests, which Alpaca's adapter sends each request through, once | `execution.brokers` |
   | urllib3, which botocore leaves some of its errors in, and whose connection pools Alpaca's adapter subclasses so each call's deadline can shut the sockets they hold | `adapters` and `execution.brokers` |
   | rfc8785, the one codec's canonical JSON | `core` |

   The `ithildin` tool, which lives in `runtime.ithildin`, imports only `core`, `adapters`, `journal` and `runtime.opening`. The supervisor imports the first three and `runtime.loop`, as rule 2 says. `runtime.opening` opens a backtest's or shadow's account in its journal and its simulated broker, so the tool's `account open` and a backtest open an account the same way, and opens paper's in its journal alone, since execution's first recover reads Alpaca's half. It imports `core`, `adapters`, `execution`'s opening and the simulated broker. The import test admits only those two modules of `execution` and its brokers, so the tool reaches no send, no kill switch and no risk gate through it. The import test gives each of the three that narrower arrow of its own and allows nothing more.

### How tests hold the rule

An import the running code works out from a string would pass the test unseen, so the test refuses every way to write one. One module is let through, `alpha/bundled.py`, which compiles the model a [strategy bundle](../design.md#where-a-strategy-comes-from) holds. What that model may import is judged by `core/model_code.py`, whose rule on run-time imports is the one the test calls.

A test reads every module's imports with Python's `ast` module and fails on an arrow the diagram does not draw, an import of `journal` from a module other than its four importers included. A package's `__init__.py` runs whenever a module beneath it is imported, so the test holds it to the rule of every box beneath it too, and `runtime/__init__.py` and `execution/__init__.py` may import only `core`. A second test runs a day under the supervisor against a fake broker that fails on five things.

1. An order whose client order id has no approval in the journal.
2. An order whose `sending` entry is not yet stored in the journal.
3. A client order id it has already received.
4. An order that differs in any field from the one its `decision` entry plans.
5. A cancel whose `cancel` entry is not the newest entry stored about its order, since a cancel is journaled before it is sent, the kill switch's included.

The fake broker refuses all five today, so a pair-keeping cancel meets the fifth check in every test that drives one. The day this doc proposes also pulls the kill switch and answers one cancel with a 429, so the kill switch's cancels and a cancel retried after a 429 meet the fifth check too. [#237](https://github.com/l3a0/ithildin-runtime/issues/237) builds the kill switch's cancels of every order the journal holds acknowledged, and [#273](https://github.com/l3a0/ithildin-runtime/issues/273) the retry after a 429, so that day waits on [#273](https://github.com/l3a0/ithildin-runtime/issues/273). The fake broker applies the fifth check in every test that runs against it, so each other path that sends a cancel meets the check in the test that drives that path.

Together they turn acceptance test 3's claim that no order reaches the broker adapter without passing the gate into something executed rather than reviewed. That test, in [How the four acceptance tests exercise it](10-quality.md#how-the-four-acceptance-tests-exercise-it), checks that the risk gate refuses an order over each limit and that nothing bypasses it.

### What the rule costs

The price is two more tests to keep in step with the diagram, and a module that needs a sibling has to argue for a new arrow. The `journal` package adds one more package to that price, with four arrows into it for the test to hold.
