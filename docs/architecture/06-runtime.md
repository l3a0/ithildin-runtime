# Architecture, section 6: Runtime

This page is section 6 of [the architecture](00-README.md), in the order of the arc42 template. It answers what happens while the platform runs: a decision's data flow, a trading day, faults, and the life of an order and of a run.

## Contents

- [Data flow](#data-flow)
  - [What the data flow guarantees](#what-the-data-flow-guarantees)
- [One trading day](#one-trading-day)
  - [The day at a glance](#the-day-at-a-glance)
  - [The whole decision in order](#the-whole-decision-in-order)
  - [Before the first decision](#before-the-first-decision)
  - [Phase 1: read the data and recover](#phase-1-read-the-data-and-recover)
  - [Phase 2: decide](#phase-2-decide)
  - [Phase 3: send](#phase-3-send)
  - [What the sync thread does between decisions](#what-the-sync-thread-does-between-decisions)
  - [After the close](#after-the-close)
  - [What a missing daily report pages](#what-a-missing-daily-report-pages)
  - [The comparison with a replay of the same day](#the-comparison-with-a-replay-of-the-same-day)
  - [What a missing comparison pages](#what-a-missing-comparison-pages)
  - [A new release over an open sample, on paper](#a-new-release-over-an-open-sample-on-paper)
  - [The outcome match and the retiring check](#the-outcome-match-and-the-retiring-check)
  - [If an instance dies in the middle of a send](#if-an-instance-dies-in-the-middle-of-a-send)
- [When something is wrong](#when-something-is-wrong)
  - [A missing or stale bar](#a-missing-or-stale-bar)
  - [A restart before the data is ready](#a-restart-before-the-data-is-ready)
  - [The risk gate refuses an order](#the-risk-gate-refuses-an-order)
  - [The book and the broker disagree](#the-book-and-the-broker-disagree)
  - [The kill switch and the dead-man check](#the-kill-switch-and-the-dead-man-check)
  - [Every alarm and its drill](#every-alarm-and-its-drill)
- [The life of an order](#the-life-of-an-order)
  - [How an order leaves `InDoubt`](#how-an-order-leaves-indoubt)
  - [What the next decision does with `Abandoned` and `Lost`](#what-the-next-decision-does-with-abandoned-and-lost)
  - [What halts as unmatched](#what-halts-as-unmatched)
  - [What becomes of an order after its cancel](#what-becomes-of-an-order-after-its-cancel)
  - [How an order reaches `Cancelled`](#how-an-order-reaches-cancelled)
- [The life of a run](#the-life-of-a-run)
  - [What `Preparing` does](#what-preparing-does)
  - [Where the run's state is kept](#where-the-runs-state-is-kept)
  - [How a halt differs from a failure](#how-a-halt-differs-from-a-failure)
  - [Who clears a halt](#who-clears-a-halt)
  - [When the run stops](#when-the-run-stops)
  - [When the read after the close goes wrong](#when-the-read-after-the-close-goes-wrong)

## Data flow

A data flow diagram shows the components, the order they talk in, and each point where a call crosses a trust boundary. A trust boundary is a line where what a caller may do changes, such as the edge of execution, the only component that holds the broker key. Threat modeling starts from these crossings, because that is where data can be read, changed or forged, so each one needs a stated protection.

Two figures follow. The first shows where each component runs, and the second the order they talk in. In both, the dashed boxes are trust boundaries, the cylinders are stores, and the rounded boxes are things outside the platform.

The figure below is a C4 deployment diagram. It places each component and store inside the VM or the AWS account that holds it, and draws the other systems outside. It draws no flows.

```mermaid
flowchart TB
    subgraph tb_person["Trust boundary: a person's machine"]
        person(["Owner or operator,<br/>with the ithildin tool"])
    end
    subgraph tb_github["Trust boundary: GitHub"]
        registry(["Signed release image"])
    end
    subgraph tb_marketlake["Trust boundary: marketlake's AWS account"]
        lake[("Sealed partitions,<br/>segments and ledgers")]
    end
    subgraph tb_broker["Trust boundary: Alpaca"]
        brokerx(["Broker"])
    end
    subgraph tb_alert["Trust boundary: alert vendors"]
        alert(["Heartbeat and push"])
    end
    subgraph tb_time["Trust boundary: AWS's time service"]
        times(["Two time servers"])
    end
    subgraph tb_account["Trust boundary: the environment's AWS account"]
        subgraph tb_vm["Trust boundary: the VM"]
            sup["Supervisor"]
            data["Data"]
            models["Alpha, risk, cost and<br/>portfolio construction"]
            mon["Monitoring"]
            d2[("Security master,<br/>in the release image")]
            subgraph tb_exec["Trust boundary: execution, the only role with the broker key"]
                exec["Execution"]
            end
        end
        queue["Queues"]
        secret[("Secret store")]
        d1[("Run records")]
        d3[("Journal")]
        d4[("Daily reports")]
        d5[("Account controls")]
    end

    sup ~~~ mon
    data ~~~ d2
    models ~~~ tb_exec
    tb_vm ~~~ queue
    tb_vm ~~~ secret
    tb_vm ~~~ d1
    queue ~~~ d3
    secret ~~~ d4
    d1 ~~~ d5
    tb_person ~~~ tb_account
    tb_github ~~~ tb_account
    tb_marketlake ~~~ tb_account
    tb_broker ~~~ tb_account
    tb_alert ~~~ tb_account
    tb_time ~~~ tb_account

    classDef boundary fill:none,stroke-dasharray:6 4
    class tb_person,tb_github,tb_marketlake,tb_broker,tb_alert,tb_time,tb_account,tb_vm,tb_exec boundary
```

In the second figure, the numbers give the order of one decision on paper, and a sub-number, such as 9.2, names one arrow of a step that has several. Flow 0 happens before the session, and flow 15 whenever a person acts. Flow 16 runs on threads of each process's own, whether or not a decision is under way. In shadow, flows 6, 10 and 11 go to the simulated broker and cross nothing, and no broker key exists. Execution reads the hard caps in its recover stage and stores the book, the caps as read and the valuation for the risk model and portfolio construction, in flows 7.4 and 7.5. Where a strategy asks for its [holdings](05-building-blocks.md#a-model-may-read-its-own-strategys-holdings), flows 7.5 and 8.1 carry them too.

The figure below is a C4 dynamic diagram. It draws the same components, stores and boundaries as the deployment diagram above, with the flows of one decision between them.

```mermaid
flowchart LR
    subgraph tb_person["Trust boundary: a person's machine"]
        person(["Owner or operator,<br/>with the ithildin tool"])
    end
    subgraph tb_github["Trust boundary: GitHub"]
        registry(["Signed release image"])
    end
    subgraph tb_marketlake["Trust boundary: marketlake's AWS account"]
        lake[("Sealed partitions,<br/>segments and ledgers")]
    end
    subgraph tb_broker["Trust boundary: Alpaca"]
        brokerx(["Broker"])
    end
    subgraph tb_alert["Trust boundary: alert vendors"]
        alert(["Heartbeat and push"])
    end
    subgraph tb_time["Trust boundary: AWS's time service"]
        times(["Two time servers"])
    end
    subgraph tb_account["Trust boundary: the environment's AWS account"]
        subgraph tb_vm["Trust boundary: the VM"]
            sup["Supervisor"]
            data["Data"]
            models["Alpha, risk, cost and<br/>portfolio construction"]
            mon["Monitoring"]
            d2[("Security master,<br/>in the release image")]
            subgraph tb_exec["Trust boundary: execution, the only role with the broker key"]
                exec["Execution"]
            end
        end
        queue["Queues"]
        secret[("Secret store")]
        d1[("Run records")]
        d3[("Journal")]
        d4[("Daily reports")]
        d5[("Account controls")]
    end

    registry -->|"0 image"| sup
    sup -->|"1 plan"| d1
    d1 -->|"2.1 event"| queue
    queue -->|"2.2 event"| data
    lake -->|"3.1 bars and quotes"| data
    d2 -->|"3.2 instrument ids"| data
    data -->|"4 snapshot"| d1
    secret -->|"5 broker key"| exec
    brokerx -->|"6 order states, fills, positions, cash, records"| exec
    exec -->|"7.1 journal entries"| d3
    d3 -->|"7.2 replay"| exec
    exec -->|"7.3 account file"| d1
    d5 -->|"7.4 hard caps"| exec
    exec -->|"7.5 book, caps as read,<br/>valuation"| d1
    d1 -->|"8.1 snapshot, book,<br/>caps as read, valuation"| models
    models -->|"8.2 forecast, signals,<br/>constraints, costs, target<br/>and how it was sized"| d1
    d1 -->|"9.1 target, constraints, snapshot"| exec
    d5 -->|"9.2 switches, caps, lease, halts, releases"| exec
    exec -->|"9.3 every step, before it happens"| d3
    exec -->|"9.4 lease taken, taken over and released"| d5
    exec -->|"10 approved orders, and cancels"| brokerx
    brokerx -->|"11 answers and fills"| exec
    exec -->|"12 send outcome"| d1
    d1 -->|"13.1 results, halts"| mon
    d3 -->|"13.2 orders and fills"| mon
    mon -->|"14.1 daily report and<br/>comparison with a replay"| d4
    mon -->|"14.2 pings and alarms"| alert
    person -->|"15.1 switch, clears, overrides,<br/>releases, hard caps, owner's records"| d5
    person -->|"15.2 clear and override entries"| d3
    person -->|"15.3 lease cleared, after its clear entry"| d5
    times -->|"16.1 time"| data
    times -->|"16.2 time"| exec
    times -->|"16.3 time"| mon

    classDef boundary fill:none,stroke-dasharray:6 4
    class tb_person,tb_github,tb_marketlake,tb_broker,tb_alert,tb_time,tb_account,tb_vm,tb_exec boundary
```

Flows outside one decision, such as pin writes and a failure's direct alarm route, are drawn in [Where it runs](07-deployment.md#where-it-runs).

The table below names each flow of the dynamic diagram that crosses a trust boundary, by its number there.

**Table:** Each flow that crosses a trust boundary

| Flow | Crosses | What could go wrong | What protects it |
| --- | --- | --- | --- |
| 0 image | GitHub into the VM | A forged or altered release runs | The VM checks the pinned digest and its attestation, and refuses otherwise |
| 1, 4, 7.1, 7.3, 7.5, 8.2, 9.3, 12, 14.1 writes | The VM into storage | A component overwrites or forges a record | Each component has its own role, every write is create-only with its SHA-256, and the journal chains by hash |
| 9.4 lease | The VM into storage | A holder that lost the lease rewrites it | Among the runtime's roles, only execution's rewrites an account's lease, a take on the tag it read and a renewal or a release on the tag its own last write returned, so a stale holder's write is refused. Execution creates one only where an absent lease allows it, and the bucket refuses every delete there |
| 7.2, 8.1, 9.1, 13.1, 13.2 reads | Storage into the VM | A component acts on a changed blob | Each read checks the SHA-256 its result or header lists, the journal also chains by hash, and a mismatch halts |
| 2.1, 2.2 event | Storage to a component's queue | A forged or lost event starts or starves a step | An event only wakes a component, which reads the stored blob itself, and a missing result alarms past its bound |
| 3.1 bars and quotes | marketlake's account into the VM | Bars or quotes are changed, withheld or stale | Only the data worker's role reads them, read only, each object's SHA-256 is checked, and a missing, stale or quarantined input halts |
| 5 broker key | Storage into execution | The key leaks to another process | Only execution's role reads it, it stays in memory and is never mounted, and a key has no withdrawal route |
| 6, 11 broker answers | Alpaca into execution | An answer is lost, or shows an order the platform did not send | A lookup settles doubt, reconciliation compares the journal with the broker, and an unmatched order or fill halts |
| 7.4, 9.2 controls | Storage into execution | A switch or a halt is missed, or a cap is | Execution reads the hard caps in its recover stage, for the risk model and portfolio construction, and again as each order's send begins. It reads them once more, with the other controls, right before each broker call, and an unreadable control halts |
| 10 orders and cancels | Execution to Alpaca | An order is sent twice or around the gate, or a cancel is sent with no record | One order path through the gate, each step journaled before the send, and a client order id on every order. A cancel skips the gate on purpose, so it is journaled first and sent only while the account's lease tag is unchanged |
| 14.2 pings and alarms | Monitoring to vendors | An alarm is lost or forged | Each environment holds only its own checks' addresses and its own push topic's address, and the dead-man check pages when pings stop. On paper and live the SNS subscription also holds the owner's email address, written by hand. No runtime VM, parameter or EventBridge route holds marketlake's topic address, no tracked file holds a push topic's. Only monitoring and the forwarder on the host hold that address, and outside the VM the session-ready route and the environment's ntfy integration on healthchecks.io hold it, each written by hand. Every other process writes its alarm to the host's journal, and the forwarder pages only lines whose unit, as the journal records it, is one of the runtime's, so no worker can post to the topic. The owner writes the session-ready route's address by hand, so no OpenTofu state holds it: the owner creates the route's API destination by hand and `infra/modules/session_ready` names it only by its ARN, since OpenTofu reads every attribute of a resource it manages into its state, and the drill checks that the route names this environment's topic and never marketlake's |
| 15.1, 15.2, 15.3 person's writes | A person's machine into storage | Someone else acts as the owner | Each person has their own credential, on live only the owner's role writes the release and override keys or clears a lease, on every account only the owner's role writes the hard caps and an owner's record, and CloudTrail records each write and delete |
| 16.1, 16.2, 16.3 time | AWS's time service into data, execution and monitoring | An answer is forged, late, withheld or wrong, since nothing authenticates it | Both servers have to be fresh and within the bound, so one forged answer can only halt, apart from hiding what neither of the machine's clocks shows until the other server's next answer, or for 300 seconds without one. Both forged hide any fault. A reply counts only from the address asked and with the random bytes sent, its 48 bytes are checked by value, the public server's address rests on a lookup nothing authenticates and has to be a global one, and a handler reads the last answers from memory, as [The time servers](03-context-and-scope.md#the-time-servers) says. Execution's send stage judges a reading before it claims a decision and at each read of an order's last moment, and [#258](https://github.com/l3a0/ithildin-runtime/issues/258) built monitoring's |

The security master is the table that maps each ticker to the platform's own instrument id, so a vendor's renamed ticker does not become a new instrument. Every run record is kept after the run, and its header names the blobs it came from. That is what makes each decision readable afterwards.

### What the data flow guarantees

**Table:** The three rules at a glance

| Rule | What it prevents | Flows |
| --- | --- | --- |
| Only execution talks to the broker | An order sent around the gate, or a fill nobody journaled entering the book | 6, 10, 11 |
| The current book comes from the journal | The broker's view quietly replacing the platform's record | 6, 7.1, 7.2, 9.3 |
| Bars and quotes reach the models only after they are recorded | A model acting on a number nobody can read back | 3.1, 4, 8.1 |

#### Only execution talks to the broker

An order sent from anywhere else would escape the gate. So only execution talks to the broker. Several execution instances run, and any of them may send, but only while it holds the account's lease, so one sends at a time. The broker's acks, fills, positions, open orders and cash come back the same way. Monitoring reconciles against the account file execution wrote rather than asking the broker itself.

Every order carries the platform's stamp, a client order id naming its strategy and decision, or for a contract-suite run's order the run's start. The journal maps the broker's order id to it on each ack, as design.md's `### Orders the platform did not send` says.

The figure below is a component-level flowchart of execution's check on each fill or order the broker reports.

```mermaid
flowchart TD
    fill["The broker reports a fill or order"] --> sent{"Does the journal show this order as sent,<br/>is it not a late order under an older lease,<br/>and is the fill within its quantity?"}
    sent -- "Yes" --> book["Journal the fill into the strategy's book"]
    sent -- "No" --> halt["Journal it as received, and halt"]
```

A broker's liquidation and a late order under an older lease take the "No" path too. Without the halt, a fill nobody journaled would enter the book and agree with the broker.

#### The current book comes from the journal

The book is the platform's own record of what it holds and what orders are open, so a broker's answer never replaces it quietly. Execution's recover stage replays it from the journal.

The broker's positions, open orders and cash are used in these places only:

1. The recover stage's reconcile.
2. Monitoring's second check.
3. The sync that opens the send stage.
4. A takeover's read of the broker's order list, which it stores.
5. The kill switch's read of open orders.
6. A sort's read of open orders.
7. The reconcile after the close, in the stage `execution/close`, which reads the broker as recover does and compares positions, open orders and cash.
8. A read of the broker's order list that gives an order in doubt its broker id. It supplies an id, checks each row against the order's `sending` entry, and never replaces the book.

The figure below is a component-level flowchart of the comparison between the book and the broker.

```mermaid
flowchart LR
    journal[("Journal")] -->|"replay"| book["The book"]
    broker(["Broker's positions,<br/>open orders and cash"])
    book --- cmp{"Do they agree?"}
    broker --- cmp
    cmp -- "No, at an execution step" --> halt["Halt trading"]
    cmp -- "No, at monitoring's check" --> alarm["Alarm"]
    cmp -- "Yes" --> go["Carry on"]
```

A disagreement at an execution step halts trading rather than quietly replacing the platform's record, and one at monitoring's check alarms.

#### Bars and quotes reach the models only after they are recorded

A number nobody can read back cannot be checked later. So a model never reads a feed directly, and the data worker records which bars and quotes it read first. Every number a model acted on can then be read back, from the snapshot for what the decision read, and from marketlake for the bars. Captured market data is the first of the three things [design.md](../design.md#premise) says cannot be recovered, and marketlake is where it is kept.

The figure below is a C4 dynamic diagram.

```mermaid
sequenceDiagram
    participant W as Writer
    participant S as S3
    participant E as EventBridge
    participant Q as The reader's SQS queue
    participant H as The reader's handler
    W->>S: uploads the blob, create-only, with its SHA-256
    S-->>E: sends S3's own event for the new blob
    E->>Q: a rule generated from the input table<br/>copies the event
    H->>Q: waits by long polling
    Q-->>H: delivers the event
    H->>S: reads the blob the event names,<br/>then checks the keys the plan fixes
    H->>S: writes its outputs, and its decision result last
```

The diagram shows one write reaching one reader, so look for the event carrying only a hint and the handler reading the blob itself before it acts.

## One trading day

### The day at a glance

Every decision runs the same three phases, and one stage after the close ends the run. On shadow an evening step after marketlake's sweep then fills each order on the close. Phase 1 learns what is true at the broker, phase 2 decides what should be true, and phase 3 closes the gap.

The figure below is a C4 dynamic diagram.

```mermaid
flowchart LR
    p1["Phase 1<br/>read the data<br/>and recover"] --> p2["Phase 2<br/>decide"]
    p2 --> p3["Phase 3<br/>send"]
    p3 --> p4["After the close<br/>read the day's fills,<br/>judge each request's outcome,<br/>and store the run's stop"]
    p3 -. "next decision of the day" .-> p1
    p4 -. "on shadow, after marketlake's 18:30 sweep" .-> p5["After the sweep<br/>fill each order on the close<br/>at the official close"]
```

**Table:** Who acts in each phase, what it produces and what stops it

| Phase | Who acts | What it produces | What stops it |
| --- | --- | --- | --- |
| 1. Read the data and recover | Data and execution, with monitoring checking beside them | A snapshot of the bars and quotes read, and a book that agrees with the broker | Missing or stale data, or a book the broker disagrees with |
| 2. Decide | The alpha, risk and cost models, then portfolio construction | The target portfolio, within this decision's limits | A halt in any input, which each worker passes on, or one of its own |
| 3. Send | Execution, then monitoring | Orders at the broker and the heartbeat's ping | A failed check, a refused order or an order in doubt |
| After the close | Execution, then monitoring, then the supervisor | A result on each open order, the session's daily report and its comparison with a replay of the same day, a judgement of each request's outcome once it leaves flight, thirty minutes after the close or after the next session's close for an order on the close still working, then the run's stop | A read that fails or runs late, which pages the owner, or a difference, which halts and pages |
| After the sweep, on shadow alone | Data, then execution, then the supervisor, each in a container of the evening step | A fill of each order on the close still working, at the session's official close, and a match that judges the decision it ended | A close marketlake has not stored by the last try at 21:40, which halts and pages, and leaves the order for the next session's first recover |
| Overnight, on paper alone | Monitoring's overnight job | A comparison of an open sample's orders under paper's newest release with the recorded ones | An order that differs, which pages, or 07:45, after which it goes on the next night |

### The whole decision in order

A sequence diagram shows the same pieces in time order. This is one paper
decision with nothing wrong, for the skeleton's daily strategy. The
platform trades at any time of day and as often
as a strategy needs, so the time comes from the strategy's schedule, as
design.md's `### Strategies, schedules and decisions` says. The
skeleton trades the close, so the diagram draws its
decision at close−20, 15:40 on a full day, on marketlake's segments read before sealing, with
market-on-close orders meant to fill at the close. A strategy that decides
several times a day runs the same three phases once per decision, with the
workers left running between. The notes split it into three phases and a stage after the close. The host
keeps every worker running, the supervisor's plan starts the decision, and a
`par` block marks workers working at the same time. Each dashed arrow from
the blob store to a worker is S3's event for a blob, arriving on that worker's queue.

Alpaca [rejects a market-on-close order](https://docs.alpaca.markets/docs/orders-at-alpaca) "submitted after 3:50pm but before
7:00pm ET", so every market-on-close order on paper goes out by the cutoff in the paper account's hard caps. This doc proposes close−12 for it, 15:48 New York time on a full day, which waits on a ruling in [Proposals awaiting a ruling](09-decisions.md#proposals-awaiting-a-ruling). A simulated account's cutoff is the close itself, as design.md's `### Strategies, schedules and decisions` says. That rule
also checks the cutoff again just before each broker call, and keeps a pair
whole: the send stage cancels each accepted leg whose partner fails, before the decision halts. The session's official daily bar arrives at marketlake's 18:30 sweep that evening. Monitoring then reports how far the decision's price and the fills sat from it.

The figure below is a C4 dynamic diagram.

```mermaid
sequenceDiagram
    autonumber
    participant S as Host, a systemd timer
    participant V as Supervisor
    participant F as Blob store
    participant D as Data
    participant X as Execution
    participant B as Broker
    participant J as Journal
    participant M as Monitoring
    participant A as Alpha model
    participant K as Risk model
    participant C as Cost model
    participant P as Portfolio construction
    participant H as Heartbeat service
    participant L as Alert channel

        S->>S: starts the supervisor instances' units
    V->>F: is the kill switch blob absent?
    V->>F: writes the run's plan once under the plan's lease,<br/>naming its release
    V->>S: writes the local release file,<br/>so its path unit starts each worker's unit
    F-->>D: sends an event for the plan
    F-->>X: sends an event for the plan
    F-->>M: sends an event for the plan
    F-->>A: sends an event for the plan
    F-->>K: sends an event for the plan
    F-->>C: sends an event for the plan
    F-->>P: sends an event for the plan
    X->>F: each instance runs its Startup checks, read only,<br/>before it plans or sends
    Note over V,M: Phase 1, read the data, then recover
    D->>F: stores the snapshot, naming each bar and quote read,<br/>and data's decision result
    F-->>X: sends an event for data's result
    X->>B: asks about orders in doubt, which #35;147 builds
    B-->>X: returns each lookup's answer
    X->>J: journals each lookup's answer
    X->>B: reads positions, open orders, cash and<br/>the broker's records, then the fills,<br/>from before any not yet journaled
    B-->>X: returns positions, open orders, cash,<br/>the broker's records and the fills
    X->>F: stores the account file as read
    X->>J: journals the account file's hash, then each new record,<br/>fill and open order: a listed record moves the cash,<br/>and anything else is kept as unmatched, which halts
    X->>B: looks up each order it no longer lists
    B-->>X: returns how each one ended
    X->>F: stores each answer as it came
    X->>J: journals a read naming each stored answer,<br/>then each order that expired or was rejected
    X->>X: does the book from the journal<br/>agree with the broker?
    X->>F: reads the hard caps blob
    X->>B: reads the account's settings
    B-->>X: returns the account's settings
    X->>F: stores the settings file as read
    X->>F: reads the stored valuation and snapshot<br/>of the session's earliest decision that stored V
    X->>F: stores the reconciled book, the hard caps as read,<br/>the session's valuation and execution's recover result
    F-->>M: sends an event for execution's recover result
    Note over V,P: Phase 2, decide
    par
        F-->>A: sends an event for data's result
        Note over A,F: A strategy that reads its holdings<br/>waits for execution's recover result too
        A->>F: stores the forecast, then the signals<br/>behind it, then alpha's result
    and
        F-->>C: sends an event for data's result
        C->>F: stores each strategy's cost schedule<br/>and its cost stage's result
    and
        F-->>K: sends events for data's and<br/>execution's recover results
        K->>F: stores the constraints and risk's result
    end
    F-->>P: sends events for data's, alpha's, risk's, cost's<br/>and execution's recover results
    P->>F: stores the target portfolio, how it was sized<br/>and portfolio construction's result
    Note over X,J: Phase 3, send, in whichever execution instance<br/>receives the event
    F-->>X: sends an event for portfolio construction's result
    X->>X: waits for both time servers' first answers,<br/>then judges one reading of the clock
    X->>F: writes a create-only claim on the send stage,<br/>naming its process's writer, its runner<br/>and a token of this call
    Note over X,F: An instance that finds a live runner's claim<br/>stores no result and waits for that runner's result
    Note over X,F: An instance that finds a gone runner's claim<br/>takes its stage over and sends no new order
    X->>B: reads positions, open orders, cash,<br/>the broker's records and fills since recover
    B-->>X: returns its state now
    X->>F: stores that read of the broker
    X->>J: journals its hash
    X->>J: journals any new fill under its fill id,<br/>and each new record as an outside entry
    X->>X: does the book from the journal<br/>agree with the broker?
    X->>X: runs the daily loss stop's test,<br/>with no order needed
    Note over X,J: a halt of any step since the claim still runs<br/>this test, with no broker, before the decision ends,<br/>where its inputs can be read and the store answers
    break the day's loss is past the stop
        Note over X,J: execution records the firing<br/>and halts the decision. The report, the ping<br/>and the read after the close still run
    end
    X->>X: the order manager plans the orders
    X->>J: journals the whole target portfolio and its<br/>planned orders, and the cancels and replacements<br/>that #35;272 builds
    X->>X: asks the risk gate about every planned order,<br/>and sends nothing where one is refused
    X->>X: is it before the cutoff?
    opt a resting order the plan cancels or replaces,<br/>which #35;272 builds
        X->>F: takes the account's lease
        X->>J: journals the cancel
        X->>F: is no run or account halt stored<br/>or on the plan's lease?
        X->>F: is its own send result empty?
        X->>F: is the lease tag unchanged?
        X->>X: is it before the cancel cutoff?
        X->>B: cancels by the broker's order id<br/>that the journaled answer holds
        B-->>X: answers cancelled, filled first or accepted,<br/>or gives no answer
        opt accepted, or no answer
            X->>B: looks up once by the broker's order id
        end
        X->>J: journals the old order's outcome or its doubt,<br/>any fill included
        X->>F: releases the account's lease
    end
    loop each order the order manager plans,<br/>a replacement only if its old order settled
        X->>F: takes the account's lease
        X->>J: finds the order in its plan
        X->>F: reads the hard caps
        X->>J: journals the intent
        X->>F: is the switch absent, no halt stored, its own<br/>send result empty and the strategy not off?
        X->>F: reads the files the plan was made from
        X->>J: replays the book
        X->>F: does the loss stop let this order go?
        X->>X: judges one reading of the clock: is it<br/>before the order's last moment?
        X->>X: runs the risk gate check at that reading's time
        X->>J: journals the approval
        X->>X: judges one reading of the clock: is it<br/>before the order's last moment?
        X->>J: journals the sending entry
        X->>J: replays the book again
        X->>F: are the hard caps' limits unchanged?
        X->>F: is the switch absent?
        X->>F: is no run or account halt stored<br/>or on the plan's lease?
        X->>F: is its own send result empty?
        X->>F: is the lease tag unchanged?
        X->>F: does the loss stop let this order go?
        X->>F: is the strategy not off,<br/>and no halt of its stored?
        X->>B: asks the broker for its clock
        B-->>X: returns the broker's time
        X->>F: stores the read under the order's own key
        X->>X: does the broker's time lie within 2 seconds<br/>of the platform's send and receive times?
        X->>X: judges one reading of the clock: is it<br/>before the order's last moment?
        X->>B: sends the order, with its client order id
        B-->>X: answers
        X->>J: journals the broker's answer
        X->>F: releases the account's lease
    end
    alt a leg rejected, abandoned or unsent while another<br/>of its strategy is accepted, which #35;149 builds
        opt a partner in doubt
            X->>B: settles it once, by the broker's order list<br/>and a lookup by the broker's order id
        end
        loop each accepted leg, unless the settle<br/>found every leg accepted
            X->>F: takes the account's lease
            X->>J: journals the cancel
            X->>F: is the lease tag unchanged?
            X->>B: cancels the leg by the broker's order id
            B-->>X: answers cancelled, refused, filled first<br/>or pending, or gives no answer
            X->>J: journals the entry the broker's copy decides
            opt no answer
                X->>B: looks up once by the broker's order id
                X->>F: stores the lookup as it came
                X->>J: journals what settles,<br/>and never sends the cancel again
            end
            X->>F: releases the account's lease
        end
        X->>L: alarms with the step to take at the broker first,<br/>then each leg and its broker id
    end
    X->>F: stores the send outcome<br/>and execution's send result
    F-->>M: sends an event for execution's result
    M->>F: reads each job's last-run record
    opt a job that runs apart from a decision is past its bound
        M->>L: pages on it
    end
    M->>F: stores monitoring's status
    M->>H: pings the heartbeat service
    M->>F: stores monitoring's result
    M->>F: at the session's last decision, compares the session's<br/>orders with a replay and stores that result
    Note over V,J: Five minutes after the close, at the session's last decision
    X->>B: reads the day's fills, positions, open orders,<br/>cash and the broker's records
    B-->>X: returns the day's fills, positions, open orders,<br/>cash and the broker's records
    X->>J: journals each fill,<br/>and each record as an outside entry
    X->>X: reconciles the book
    X->>F: stores a result saying, for each order of the session,<br/>whether it is settled or still open
    M->>F: reads that result, a halt included,<br/>and stores the session's daily report once
    V->>F: waits for the close's, the report's and the comparison's results,<br/>as for every stage's
    V->>J: thirty minutes after the close, judges each request<br/>that has left flight against its outcome
    V->>F: once the run's end has passed, monitoring has recorded<br/>each ping-only entry, that judgement has run<br/>and every blob a stored halt names is stored,<br/>stores the run's stop
    Note over V,J: A read that fails or finds a difference halts and pages,<br/>and the supervisor still stores the stop<br/>unless its halt names a blob storage does not hold.<br/>A read that misses its written time stalls,<br/>and the supervisor stores no stop
```

### Before the first decision

1. Each execution instance runs the charter's Startup step, the read-only checks listed there, in that order, as this doc proposes for [#11](https://github.com/l3a0/ithildin-runtime/issues/11).
2. It plans and sends nothing until they pass.
3. A halted instance whose digest and journal checks passed still takes a dead runner's send stage over, cancels a stranded leg and serves the kill switch, and [Every change can be undone or switched off](../design.md#every-change-can-be-undone-or-switched-off) says what else a failed check still serves.

### Phase 1: read the data and recover

A run that starts on a book the broker disagrees with would trade the wrong difference. So this phase ends in a comparison, and a difference halts.

1. **Data reads the bars and the quotes.** It reads what the decision's lookback needs from marketlake, 60 sessions of each ETF, then, for a decision inside its session, one capture's quote of each, and records which ones it read before any model sees them.
2. **Execution waits for that snapshot,** and for its own send result and its read after the close of the decision before, a halt included, so it reads the broker at the decision's own time and after the last decision's orders went out.
3. **Execution recovers,** in the steps below. They end in a comparison of the book, replayed from the journal, with the broker's positions, open orders and cash. Ahead of the comparison, recover reads the broker's own records, such as fees and dividends, and journals each one. A fee, debit interest or a dividend inside its written range moves the book's cash, so a cash difference it explains in full passes, and any other difference halts. A record that halts enters no book's cash, a repeat with other content is kept beside the first, and a record posted late is still fetched, as design.md's `## Decisions` records for [2026-11-05](../design.md#2026-11-05), [2026-11-24](../design.md#2026-11-24) and [2026-11-26](../design.md#2026-11-26).
4. **Execution stores what the risk model and portfolio construction read:** the book, the hard caps as it read them and the session's valuation.

#### What recover does, step by step

The stage is `execution/recover.py`, and its reads of the broker and what the journal takes from them, steps 3 and 5 to 7, are `execution/sync.py`'s, which the send stage runs too. It waits for the decision's time, having written nothing, and then works in this order.

1. It reads data's result and its snapshot, and passes a halt in either on. Where data halted on a snapshot it could not store or read back as stored, a price of unstated kind or a quote that cannot be read, it holds the account first, as `execution/holds.py` says, because data does not know the account.
2. It stores each answer this process still owes the journal. It then meets the breakers, before its first call of the broker or the journal: an open breaker refuses the decision, or makes its one probe once the 60-second hold has passed, as [how a breaker closes and its halt releases](../design.md#timeouts-and-breakers-how-a-breaker-closes-and-its-halt-releases) says. It then takes one reading of the journal. It journals a `hold` entry for each halt in the account's halts folder that no entry names. It then settles each plan a send stage left unfinished, under the rule below, and sends none of its orders. An order that stays unsettled halts here.
3. It reads the broker's positions, open orders and cash, then the records the broker booked on its own, through `Broker.activities`, and then its fills. The records and the fills are asked from the same time, which `fills_since` gives. The fills come last, so a record or a fill that lands between two reads shows as a difference and never as a match.
4. It stores the five reads as one capture, `account.json`, before anything in them is compared.
5. It journals a `read` entry that names the capture, and then halts where any of the five did not come whole.
6. It journals what the broker listed, as `execution/outside.py` sorts it, and halts on anything that holds the account, ahead of any lookup.
    1. Each record the journal does not hold. A fee, debit interest or a dividend inside the range `execution/records.toml` writes for its kind is an `outside_record`, which moves the book's cash. Any other record is an `unmatched_record`: a deposit, a withdrawal, a type off the list, an amount outside its range, one with more places than cash holds, and a repeat of a held id with other content. An identical repeat is skipped.
    2. Each fill the journal does not hold. A fill of an order the platform sent is a `fill`, and a repeat whose content differs from the fill held under its id is a `disputed_fill`. Any other fill is an `unmatched_fill`: one of no order the platform acknowledged, one on an order that has ended, one past its order's quantity or on its other side, one for zero shares or at no price, and one carrying a correction's id, which no rule reads yet.
    3. Each open order under a broker's id no `ack` mapped, which is an `unmatched_order`.

    An unmatched entry moves nothing and is kept as it came. The book halts while one stands, so it holds the account until a `clear` naming its entry number, journaled after it, passes the release test in `core/release.py`, which `Journal.view` reads for each such entry. That clear moves nothing into the book, so recover's comparison with the broker still halts on what the entry stands for until the book takes it in, which [#333](https://github.com/l3a0/ithildin-runtime/issues/333) builds for a cash record and defers, since no cash record has been held on shadow or paper. A fill enters through an `outside_fill` entry, which ends the fill's own hold with no `clear`, as [How a confirmed fill enters the book](05-building-blocks.md#how-a-confirmed-fill-enters-the-book) says. Nothing is kept as unmatched while an order is `Sending` or `InDoubt`, because that order could own it, so the read halts instead. A record or a fill whose own id the journal refuses halts and is kept only in the capture.

    Each unmatched entry also pulls the account's kill switch under the name `outside-<n>`, where `n` is the entry's number, so execution's pass cancels what rests at the broker before the auction. Recover makes the pull before its read, and reads the journal again after it. Execution creates the switch only where none stands, as [The session account check](../design.md#the-session-account-check) says.
7. It looks up, by the broker's id, each order the broker no longer lists and whose fills do not explain it, and each pending `row_cancel` whose id the broker no longer lists, through `OrderPath.row_lookup`, which journals an answer only where it settles the cancel. Each answer is stored as it came, and a `read` entry names it, before anything judges it. An order that `expired` or was `rejected` is journaled so. Any other answer halts, naming where the answer is stored. An order whose cancel is unsettled is judged by the cancel's own rule instead, and where its answer settles nothing the comparison in step 8 halts. Where that answer halts, its `cancel_answer` lands in the journal once. A rerun after a kill, or a second instance, that gets the same answer at the same time finds it there and adds none. A journal that does not answer that check pages an outage naming the order and the stored answer, and journals no `cancel_answer`. Every stored answer the journal names is listed in the result in the journal's order, then any this attempt stored that the journal does not name. That holds on a halt too, and on an outage. Either lists from the journal as the lookups last read it, and reads it no more, so the halt or outage that stopped them is the one told. So a rerun, or a second instance, that finds an order already ended gives the result the run that asked gives.
8. It takes a second reading of the journal and compares it with the capture through `core.reconcile`. Any difference halts, with every one of them in the reason, and holds the account.
9. It reads the account's settings, its configuration and, unless paper's caps say it is not read, its whitelist of withdrawal addresses, stores them as `settings.json`, and judges them against the hard caps' `broker_account` section, as [The session account check](../design.md#the-session-account-check) says. A difference halts and holds the account under `account_settings`, unless caps that need no release blob leave it out of `holding_causes`. It reads the caps blob once, before it asks the broker for the settings, because the blob says whether the whitelist is read, and steps 11 and 12 take `caps.json` from the same bytes. A recover resumed after `caps.json` landed judges by the caps it stored.
10. It reads the session's valuation where an earlier decision of the session stored one, and that decision's snapshot, as [When the session's valuation is built](#when-the-sessions-valuation-is-built) says. These reads come before the first file is stored, because a stage reads nothing after it writes.
11. It parses the owner's hard caps from the blob step 9 read.
12. It stores `caps.json`, `book.json` and `valuation.json`, each with one entry. Where a strategy of the run [reads its holdings](05-building-blocks.md#a-model-may-read-its-own-strategys-holdings), it stores `holdings.json` too. The loop then stores its result.

A record the broker dates before the time the records are asked from is never fetched. That time is one day before the newest read a decision followed, or before the `sending` of the oldest order not yet ended where that is earlier, as `fills_since` says. So a record posted up to a day late is fetched again and skipped by its id, and one dated earlier is never captured and halts as a difference in cash. A split halts until [#191](https://github.com/l3a0/ithildin-runtime/issues/191) reconciles one. An order that both sides still hold open past its session's close alarms once in a process, and again after a restart, and halts nothing, because the comparison agrees.

Every halt after step 4 lists the capture in its result. A halt's reason or an alarm shows a broker's order or fill id where it is one the journal takes, an instrument where it is a name, and a client order id where it is a stamp of the platform's, and no other text of the broker's. An alarm goes once in a process, and again after a restart.

##### What a plan a crash left unfinished is

Each `decision` entry plans its orders together. A plan is unfinished where any of these is so.

1. An order of it is `Intended`, `Approved`, `Sending` or `InDoubt`.
2. An order of it has no entry while another of its orders has one.

A plan none of whose orders has an entry sent nothing and halts nothing.

##### How recover settles an unfinished plan

The receive loop runs recover only once the last decision's send stage has a result, a halt included, so the stage that left the plan has ended and its runner is finished or gone. A plan is the orders of a `decision` entry or of a `close` entry, which plans the close after a broker's trade, and one stage can leave both. Recover then settles each order of each plan through `OrderPath.settle`, which never sends one and cancels none.

1. An order with no entry, `Intended` or `Approved` is journaled `Abandoned`, with an `intent` first where it has none, since nothing of it can have left.
2. A `Sending` order gets an `in_doubt` entry, the half of the move a crash leaves unwritten, because only the writer of a `sending` may journal that nothing left.
3. An `InDoubt` order is looked up, as [If an instance dies in the middle of a send](#if-an-instance-dies-in-the-middle-of-a-send) says.

An order a lookup leaves in doubt halts the decision, naming every order of the plan with its state and when its `sending` was stored, and an order that cannot be settled does not stop the orders after it. A journal that stops answering does stop them, because each would page the same outage again, and so does a store that does not answer while a lookup is stored. The halt names every order of the plans left. Each halt sends an alarm, once in a process for one cause and again after a restart, whichever decision's file the halt names. An order given up as `Lost` halts nothing and pages, as [How an order leaves `InDoubt`](#how-an-order-leaves-indoubt) says. A crash writes no `in_doubt` entry, so either alarm can be the first a person hears of the order. Recover settles a plan before it reads what the broker lists, so an acknowledged order and an `unmatched_fill` never share one broker id.

##### From when fills are read

Recover asks for the fills since one day before the earlier of two times, and never since before the account was opened, with no day taken off that. Fills before the opening are in the account's opening cash.

1. The newest `read` entry of a recover whose decision has a `decision` entry after it, so its fills were all journaled. A `read` alone proves nothing, because a recover that stored one and then halted has journaled no fill of it.
2. The `sending` entry of the oldest order that has not ended.

With neither time, it asks since the opening, and a fill at that time itself is read.

##### What a second attempt goes on from

A crash, or a second instance, can run one decision's recover twice. A second attempt reads the broker again and goes on from what the first stored.

1. A read that differs is stored at the capture's next attempt number, with an alarm that says what differs. The first capture is the one that counts. Where the account moved between the two, in its positions, its open orders compared by the broker's id, its cash or a fill the first lacks, the attempt halts, because files made from the first would be stale. So does a later read that did not come whole, or that lacks a fill the first held without asking from after that fill's time. Such a halt first journals a `read` entry for each capture, the later one under `execution/unjudged`, and nothing else from either. A read whose pages alone came later, or whose fills from a later time leave out one the first held, goes on. Where an order is in doubt then, the later capture is named under `execution/unjudged` all the same.
2. A fill or an end another attempt journaled is seen on a new reading of the journal and not repeated.
3. `caps.json`, `book.json`, `valuation.json` and, where a strategy asks for it, `holdings.json` are each read back where they are stored, and only a missing one is built. The holdings are always those of the stored book, even where the journal has grown since. So the owner can rewrite the caps and the journal can grow between two attempts, and both attempts end in the same files. The caps' key and SHA-256 come from the stored file's header. An attempt that read its caps before a second instance stored `caps.json` from a rewritten blob halts and holds the account, since those caps did not judge its settings.
4. Where `book.json` is stored, the valuation is of that book and never of a new replay, unless an earlier decision of the session stored V, which the attempt then copies. A stored book that differs from this attempt's in anything but the journal entry it replayed through halts, and so does a stored valuation other than the one the attempt built from that book or copied, and stored holdings other than that book and its fills give.

A file of another release, format or configuration halts, because this release did not write its fields.

##### When the session's valuation is built

V is the book at the official closes of the session before, worked out by `core.value_book`. The session's earliest recover that stores V builds it. Each later decision's recover copies it under its own decision. So a fee or a broker's correction journaled between two decisions reaches the day's loss and the gate's check on the book, which halts on a correction after V, and is never folded into a V built again. Recover finds the source in four steps.

1. **It lists the session's earlier decisions.** Each recover journals its `read` entry before it stores V, so the journal's recover `read` entries name every earlier decision of the session whose recover got that far. `journal.earlier_in_session` lists them, oldest first. A decision belongs to the latest session whose open is at or before it.
2. **It reads their recover results, oldest first.** The first that holds no halt is the source, and it must list its `valuation.json` exactly once, or the recover halts. A halted result is read and passed over. A result or a file that cannot be read halts, naming its key, and so does the source's data result or snapshot.
3. **It compares the two snapshots.** V was worked out from the source's snapshot, and this decision's marks come from its own. A change of series between the two is in neither snapshot's lookback, so it would read as a gain or a loss. So each instrument V holds, and each the book holds or works, must be of one series at its bar of V's session in both snapshots, and a bar missing from either halts too. The halt names the instrument and both series. A close of V's session in this decision's snapshot other than the mark V holds halts too, because data replaced that close after the source read it, and the copy would measure the day's loss from the old one. Every later decision of the session compares with the same source, so either halt stops the rest of the session.
4. **It copies or builds.** With a source, `valuation.json` holds the source's V, and its header names the source's result and file. With none, the recover builds V from its own book and snapshot, unless the journal's newest `sending` was stamped strictly after the prior session's close. That order was checked against a V no decision of the session stored, so the recover halts rather than build another. An order sent at the close itself belongs to the session that closed.

Each halt in steps 2 to 4 stops every later decision of the session the same way, because each later decision reads the same earlier results and the same journal. No clear applies, since a recover's halt ends with its decision. The next session's first recover builds a new V, and no decision reads the day's loss until then, as [When the stop is tested](#when-the-stop-is-tested) says.

V leaves out a fill an `outside_fill` brought in where the broker dates it after the close V is built at, so what the trade made or lost is in the day's loss. With made-up numbers, 100 shares closed at 50 and the broker sold them at 45. V without the fill is 5,000 and the day's loss is 500. With it V would be 4,500, and the loss would read as 0.

The price is two things.

1. A fee for that trade that the journal holds when V is built stays in V, because V takes the cash as the journal holds it. So the day's loss is short by that fee.
2. A fill dated in one session and confirmed after that session's close is judged against no loss stop. Any decision of its own session after the fill was read halted on the unmatched entry, and the next session's V already holds it.

The daily report reads the same source, so the V it shows is the one the gate checked against.

#### Which modes build a broker

`runtime/execution_worker.py` is the one file that builds a broker, and the mode decides it.

**Table:** What the execution worker builds in each mode

| Mode | What it builds | What lifts the halt |
| --- | --- | --- |
| A backtest over a folder | The simulated broker, with no fault | Nothing halts, unless the stage table's row of recover is not the one the worker declares, which halts every stage of execution, or its row of send is not, which halts send alone, or its row of the read after the close is not, which halts that read alone |
| Shadow | The simulated broker, over the shadow bucket's `sim/` prefix, built afresh for each decision, each pass of the kill switch, each pass of the sync thread and each probe of the broker's breaker. It carries the faults the run's faults blob names, `runs/shadow/<run>/drills/faults.json`, which are lost cancel confirmations, orders that rest unfilled, a failure of every read of the fills until a time and one order whose request is lost, and none where the blob holds none. A blob that cannot be read or names a fault wrongly halts each decision that reads it, and the kill switch's pass then cancels with no fault, and the sync thread's pass reads with none. Each decision a blob shaped names it by its SHA-256 in its headers. A shadow run handed faults directly halts every decision, since only a backtest takes them that way | Nothing halts once `ithildin account open` has opened the account |
| Paper | Alpaca's adapter, `execution/brokers/alpaca.py`, at Alpaca's paper address, fixed as `PAPER_URL` in `runtime/execution_worker.py`, built afresh at recover and at send of each decision, at the read after the close, at each pass of a pulled kill switch, at each pass of the sync thread that finds its decision's send result stored, and at each breaker probe, once each 60 seconds while the broker's breaker is open, under the broker key read from `/ithildin/paper/broker/key` at that build, with at most two tries, each waiting at most 2 seconds to connect and 2 seconds for each next part of the answer. A key that cannot be read, or that is not the key's JSON form, halts the decision with the error's code alone, under the row The broker key cannot be read | Nothing halts once `ithildin account open` has opened the account and the key can be read |
| Live | No broker. Every decision of recover and send halts, and so does the read after the close at a session's last decision | Only the owner switches an account to live |
| An unknown mode, and a backtest over any other store | The same | The configuration |

A mode with no broker halts each decision with its reason stored, and the worker starts all the same, because a start that fails only restarts it. The kill switch's pass runs there, and with no broker it cancels nothing and alarms, naming the broker's own site. A backtest's account goes to no real store, where its opening entry and its simulated fills could never be deleted.

Shadow's simulated broker keeps one blob per call under `sim/<account>/`, which the bucket lets nobody change or delete, so a restarted worker rebuilds the same book from the same calls. A person opens the account once, before its first session, with `ithildin account open`, which writes both the journal's `opening` entry and the simulated broker's first call, as [Open shadow's account](../what-a-person-runs.md#open-shadows-account) says. Until then every decision halts on the journal that holds no opening. The simulated broker has no site, so each page that gives a person a step at the broker's site or console says instead on shadow that no step waits at a broker there. Where `ithildin switch pull` cannot confirm its cancels on shadow, it says to pull the switch again and to tell the owner if that fails the same way. Pages that ask a person to confirm positions or look a late order up at the broker still say so on shadow, and [#424](https://github.com/l3a0/ithildin-runtime/issues/424) covers them. A deploy to shadow starts on a merge, and nothing yet serves a second instance there.

### Phase 2: decide

The alpha, risk and cost models run at once, each on the blobs it needs. A strategy that [reads its holdings](05-building-blocks.md#a-model-may-read-its-own-strategys-holdings) also waits for recover. The alpha model writes two files, the forecast and the signals behind it, which are the values it fitted, such as the hedge ratio and the z-score. The risk model writes the constraints, meaning the limits for this decision, each the tighter of the strategy's own and the owner's hard cap, with the stress move [held to the stress records](05-building-blocks.md#how-the-caps-are-held-to-the-stress-moves-record). Portfolio construction builds the target portfolio within them, at the snapshot's prices, as [How a target is sized](05-building-blocks.md#how-a-target-is-sized) says.

The figure below is a C4 dynamic diagram.

```mermaid
flowchart TB
    data["Data's result"] --> alpha["Alpha model<br/>writes the forecast and<br/>the signals behind it"]
    data -->|"the snapshot"| risk["Risk model<br/>writes the constraints,<br/>each limit the tighter of<br/>the strategy's and the owner's"]
    data --> cost["Cost model<br/>writes each strategy's cost schedule"]
    data -->|"the snapshot"| pc["Portfolio construction<br/>writes the target portfolio<br/>and how it was sized"]
    alpha --> pc
    risk --> pc
    cost --> pc
    recover["Execution's<br/>recover result"] -->|"the book,<br/>the hard caps as read<br/>and the session's valuation"| risk
    recover -->|"a strategy's holdings,<br/>where it asks for them"| alpha
    recover --> pc
```

### Phase 3: send

This phase is the only one that touches the broker with an order, so it has the most checks. It has three parts: prepare once, send each order, and finish once.

The figure below is a component-level flowchart of the send stage's steps inside execution.

```mermaid
flowchart TB
    subgraph prepare["Prepare, once per decision"]
        direction LR
        a1["Step 1<br/>claim the stage"] --> a2["Step 2<br/>sync with the broker"] --> a3["Step 3<br/>run the daily loss stop's test"] --> ac["Between steps 3 and 4<br/>close what a broker's<br/>own trade left"] --> a4["Step 4<br/>plan and journal the target"] --> a5["Step 5<br/>check each quote lasts the plan,<br/>then ask the gate about it"] --> a6["Step 6<br/>check the clock"] --> a7["Step 7<br/>work through the plan"]
    end
    subgraph each["Send, once per order"]
        direction LR
        b1["Steps 1 and 2<br/>take the lease, find the order in its plan"] --> b2["Steps 3 to 8<br/>journal, check, ask the risk gate"] --> b3["Step 9<br/>make the eight checks"] --> b4["Step 10<br/>send"] --> b5["Steps 11 and 12<br/>journal the answer, release the lease"]
    end
    subgraph finish["Finish, once per decision"]
        direction LR
        c1["Step 1<br/>check every leg"] --> c2["Step 2<br/>store the outcome"] --> c3["Step 3<br/>read each job's age, then ping"]
    end
    a2 -.->|"a halt before the loss test"| h["read the day's loss with no broker,<br/>fire the stop past it, then halt"]
    prepare --> each
    each --> finish
```

The dotted arrow is the one variation the figure draws. The box between steps 3 and 4 runs only where a broker's own trade left something to close, as [What the first slice builds of these steps](#what-the-first-slice-builds-of-these-steps) says. A halt of the stage's inputs, of the sync or of a strategy's switch still runs the daily loss stop's test before the decision ends, as step 3 below says.

#### Prepare, once per decision

Four more checks sit inside these steps. The second to fourth are the ones [How a rerun never doubles anything](../design.md#rule-9-how-a-rerun-never-doubles-anything) and [Who takes over a dead send stage](../design.md#rule-9-fifth-item-who-takes-over-a-dead-send-stage) give.

1. Before the claim, the stage waits up to 5 seconds for both time servers' first answers, then judges one reading of the clock. A reading past its bound halts the decision with no claim and no plan, as a run with no broker does, and the day's loss is still read at the decision's own time. It runs on every decision, so a restarted worker's first is judged too. A cancel and the kill switch never wait on it.
2. An instance checks the kill switch when it receives the event.
3. The sync halts on an order in doubt. Recover settles every one before the send stage runs, so only another writer's entry after recover's book can leave one, and taking such a book without halting is [#877](https://github.com/l3a0/ithildin-runtime/issues/877)'s.
4. Execution halts before it plans if an entry that changes the book, and that neither its sync nor its own order loop wrote, lies past the entry its sync names.

The steps run in this order.

1. **Claim the stage.** Whichever execution instance receives portfolio construction's result writes a create-only claim on the send stage, naming its process's writer, a token of this one call, and its runner: the VM, boot, container, systemd invocation and restart count the host handed it. The token keeps a second call in the same process from reading the first one's claim as its own. An instance that finds a claim it did not write never plans for that decision, and reads whether the claim's runner is gone, as [Who takes over a dead send stage](../design.md#rule-9-fifth-item-who-takes-over-a-dead-send-stage) says. Where the runner is alive, the instance stores no result. It reads the day's loss once and fires the stop only on a reading past it. Where that read halts while the process holds a blob S3 has not stored, it stores the halt at `wait-halt.json`, as [Who stores the stop, and when](../design.md#who-stores-the-stop-and-when) says. It polls every 2 seconds for the stage's result, alarms once it has waited past 70 seconds and again each hour, and returns the result the runner stored unchanged. It holds that alarm while the journal shows an order of the decision `Sending` or `InDoubt`, since the runner may be looking it up, for at most the stage's bound of about 520 seconds from the newest `sending` and never past the cancel cutoff less the stage's margin. Where the journal cannot be read, or holds no such order, it alarms at 70 seconds. A stored result ends the wait whatever the claim names. Where the runner is gone and no result is stored, the instance takes the stage over, sending no new order, as [Who takes over a dead send stage](../design.md#rule-9-fifth-item-who-takes-over-a-dead-send-stage) says. It settles the plan under one hold of the account's lease and stores its halt as the decision's send result before it lets the lease go. The halt's reason names where each planned order now stands, what each step of the takeover said, and each leg whose partner did not go. It alarms on each order still in doubt and on each pair left with a leg that may rest at the broker, giving the step there. It takes over a `close` entry of the decision beside its `decision` entry, and leaves each accepted leg of the close working, since no leg of a close has a partner. Where the process was built with no runner, as a backtest, a replay or a test is, it takes nothing over and halts, and its reason names where each planned order of the decision stands, each order in doubt with the time its `sending` was stored, and each leg whose partner did not go. It alarms on each order in doubt. Either then reads the day's loss, which joins the reason where it fires the stop or cannot be read. Where the journal answers and holds no `decision` entry of the decision, and the loss cannot be read, a store that does not answer that reading included, the stop fires with no reading, because the call that claimed it may have read the loss past its stop and died before its firing was stored. Where an input halted the reading, the account holds under the cause `loss_unread` too, as the first attempt's halt does. Where the journal holds no `sending` entry, nothing fires and nothing holds, because no call can have lost on an order the account never sent. A journal that does not answer halts the claim as an outage before the loss is read, so nothing fires, and a settle that halts fires nothing either. All of that comes before any input is read, so an unreadable snapshot hides no order. A run that builds no broker for this stage writes no claim, because it sends nothing, and still reads the day's loss before it halts.
2. **Sync with the broker.** Every step fetches and syncs before changing state. It first stores each answer this process still owes the journal and meets the breakers, as recover's step 2 does, so an open breaker refuses the decision, or makes its one probe once the 60-second hold has passed. Then it fetches the broker's positions, open orders, cash and fills again, afresh on every attempt, and stores the read at `broker-read-<n>.json` with the first number left free. Until [#877](https://github.com/l3a0/ithildin-runtime/issues/877) lets a second attempt resume a plan the journal holds, a second attempt waits or halts at the claim, so the read lands at `broker-read-1.json`. It stores that read and journals its hash before the comparison, as the sentence on every `Broker` read in [The interfaces](05-building-blocks.md#the-interfaces) says. It journals any fill that arrived since phase 1. It also reads the broker's records and journals each ahead of the comparison, a listed one inside its range as an outside entry and any other as unmatched, as recover does. It looks up each order the broker no longer lists, stored at `send/lookup-<n>.json` and listed in its result, as recover's step 7 says. It then checks the journal's book against the broker. A fill of its own order brings the book up to date. Any order or fill the journal did not send is journaled as received and halts for a person.
3. **Run the daily loss stop's test.** It is the gate's loss reading, `loss_against`, which runs with no order needed, so a decision that plans no order still runs it. A reading past the stop fires it, as [The risk gate refuses an order](#the-risk-gate-refuses-an-order) says. A halt before this step runs the same test before the decision ends, with no broker. That covers a halt of an input's result, such as a missing forecast or a halted risk stage, a halt of the sync, and a strategy's switch that answers with no switch. A firing there names that halt in its entry, and the halt keeps its cause, so monitoring does not page on it twice. A reading after a sync that found a difference, an order in doubt or an entry that moved the book can fire and never proves the loss stayed inside the stop, because the journal's book it reads may differ from the broker's. So where it reads inside the stop after one of those, the account holds under the cause `loss_unread`, as on a loss that cannot be read. A sync that halted because its read of the broker failed or came back short compared nothing, so a reading inside the stop after it holds nothing, and the next decision reads the broker again before it sends. A store that does not answer, at the halt or at the reading, fires nothing, since the outage has already paged, with the one exception step 1 names. Once the loss reads inside its stop, step 5 also halts on a caps blob an order could not use, the whole blob and its stress age, so a decision that plans no order halts on it before its plan. The code numbers these steps 1 to 5, with the inputs' results as its step 2 and the switches as its step 4.
4. **Plan the orders and journal the target whole.** Each strategy's order manager turns the target minus that strategy's own positions and open orders into planned orders, cancels and replacements.
   - **What the stored entry holds.** One stored entry holds seven things.
     1. The target.
     2. The planned orders, cancels and replacements, each with its client order id.
     3. The journal entry it synced through.
     4. A hash and the time of the broker state it fetched.
     5. The instance running the send stage.
     6. Each strategy that is off.
     7. Each strategy whose late forecast reads as no change.
   - **What the target must name.** A target portfolio names every leg of its strategy's forecast, with a flat leg as an explicit zero. Portfolio construction halts on an instrument the strategy holds that the forecast does not name, so a target names everything its strategy's book holds, and execution halts on one that leaves an instrument out.
   - **What a strategy that is off gets.** A strategy that is off when this step reads it gets no planned orders, cancels or replacements. So its resting orders are left to the sort, and the entry names it as off. A strategy is off when any of three things holds, the same three the check before each send reads.
     1. Its off switch is set.
     2. By this doc's proposal in [How a sort runs](../halts-and-drills.md#how-a-sort-runs), a strategy halt of its is unreleased.
     3. The newest match record is too old, as [When execution refuses orders on an old record](#when-execution-refuses-orders-on-an-old-record) says.

     Being off never reads as a target of zero, so nothing it holds is sold. The close after a broker's trade still goes out past the switch-off that trade made and past the retiring check's halt at its limit, and any other halt or an old match record holds it. An off switch, a strategy halt or a match record this step cannot read halts the decision. A switch set after this step is caught by the check before each send, as [What is checked right before a broker call](../design.md#rule-9-fourth-item-what-is-checked-right-before-a-broker-call) says.
   - **What a strategy whose late forecast reads as no change gets.** It also gets no planned orders, cancels or replacements, so its positions and working orders stand, and the entry names it as read as no change. A late forecast reads as no change where the owner's written age under hard limit 3 is above 0 and the strategy's last stored forecast is within it, counted from that forecast's decision. [#54](https://github.com/l3a0/ithildin-runtime/issues/54) holds how.
5. **Ask the gate about the whole plan.** First every quote the plan's gate checks will mark, of each instrument the account holds, has a working order in or the plan orders, must still pass its check at 5 seconds for each order of the plan past the clock's `now`, from a judged reading. A reading past the clock's bound ends the plan there with nothing sent and every order of it journaled `Abandoned`, and writes no `quote_aged` hold. Where any of them already fails at that `now`, the whole plan is left to the gate. Where every one passes and one would not last, the decision halts before anything is asked, and every order of the plan is journaled `Abandoned`. A store that stops answering stops those abandons at the first it refuses, a journal that cannot be read takes none, and the next recover journals the rest where any order of the plan has an entry. On shadow and paper that halt holds no account, as [When the age is measured](03-context-and-scope.md#when-the-age-is-measured) says. Before any order is journaled as intended, the risk gate is asked about each planned order in turn, with each approved one counted open in the book the next is asked on. Nothing is stored by the asking. Where one order is refused or its check halts, nothing is sent and the decision halts. Each order then ends with one recorded outcome: the steps up to the gate's `verdict` run again for each order up to the refused one, every order still approved is journaled `Abandoned` with the reason that a partner was refused, and each order after it gets an `intent` and that `Abandoned`. Where the journal stops answering or cannot be read, the next recover journals those abandons instead, and a plan none of whose orders has an entry stays as it is, with nothing sent. The caps can be rewritten between the two asks, so an order the second ask approves is abandoned too. Where every order passes, each is asked again right before its own send, as the path always does.
6. **Check the cutoff.** Execution confirms that the market-on-close cutoff has not passed. Its clock is compared with the broker's before each new order instead, in step 9 of [Send, once per order](#send-once-per-order), so a pause after this step cannot carry an order past a cutoff the broker has passed.
7. **Work through the plan.** The order manager carries out what step 4 journaled. It cancels a resting order of the strategy's that the target no longer wants, and replaces one that should change, sending the replacement only once the old order's cancel is settled.

#### What the first slice builds of these steps

`execution/send.py` builds steps 1 to 7 for market-on-close orders and market orders for the day, in the plan's order, step 6 through each order's own check of its last moment.

Between steps 3 and 4, once the day's loss is read, it closes what a broker's own trade left, under the rule that such a trade closes the whole position ([A fill is measured from the decision](../design.md#a-fill-is-measured-from-the-decision-and-a-position-depends-on-a-market-it-does-not-control)). It works in this order.

1. It reads the day's loss. A loss it cannot read halts the decision there. A loss past its stop is journaled first and halts the decision only after the close.
2. It halts on any order whose cancel the broker has not answered, so no close is sized beside one.
3. For each strategy that is closing and still holds something, it sizes one order for each leg from the book. Each is for what the strategy holds less its working orders on the closing side.
4. It pages where this trade's close is planned for the first time, then journals the `close` entry.
5. It sends each leg alone, the larger in dollars first. A refused or held leg is paged and stops nothing else, unless the gate refused it because the loss stop could not be read. That halts the stage, and so does a leg still in doubt after its lookups, or a stop asked during them. The legs after it are then journaled `Abandoned`. A store that does not answer for a control or for the journal halts the stage too, and the next recover settles the legs after it. A quote too old at a leg also holds the account where the caps hold the cause `quote_aged`, as live's do. No leg goes out past a control nobody could read.

The decision's own plan follows. A strategy that is off plans no order in it, and an order of a close still working halts no other strategy. Any other open order whose target needs more still halts the decision, whether or not its strategy is off.

Three parts wait on later issues.

1. A plan's own cancels and replacements, and so an open order under a target that wants a change, which halts until [#272](https://github.com/l3a0/ithildin-runtime/issues/272) builds them.
2. A late forecast read as no change, which is [#54](https://github.com/l3a0/ithildin-runtime/issues/54)'s.
3. Taking a book that holds an order in doubt at the sync, which halts until [#877](https://github.com/l3a0/ithildin-runtime/issues/877) builds it. Recover settles every order in doubt before this stage runs.

An order the journal shows `Sending` or `InDoubt` after its send is looked up every 30 seconds for at most 2 minutes from the first `sending` the stage looks up, one window for the whole stage, with no lease and never sent again. One that settles `Acknowledged` lets the plan go on, once the quotes of the orders still to go would last them. Its page goes out once the lookups end with the order still unanswered, or before the next lookup on a stop, which the lookups then finish. Where the journal cannot be read after a send that may have reached the broker, the page goes out at once and says no lookup ran. A stop asked during them ends the plan once they finish, so no later order goes out past execution's stop timeout, and the stage keeps the pair whole as below. Only an off switch ends one strategy's plan and lets the rest go on: a strategy switched off before any leg of its reached the broker ends as partly sent, and the other strategies' orders go on. Any other answer than `Acknowledged`, an order still in doubt once its lookups end, a switch found after a leg of the strategy went, and any error halt the stage once each order not yet sent, from the one that failed on, is journaled `Abandoned`. Before the halt, the stage keeps the pair whole: it cancels each accepted leg of the failing strategy, after one settle of a partner left in doubt, as [Finish, once per decision](#finish-once-per-decision) says. Its alarm then leads with the step for the failing strategy's pair, which names each leg by broker id, or by client order id where the journal holds none, with its side, shares and instrument: each counts as open where the broker's site lists it and does not show it fully filled, cancelled, rejected or expired, and a leg it does not list is neither open nor filled. A leg partly filled is open. Where every one is open or fully filled and none has a cancel pending, the pair is whole and needs no step. Otherwise cancel each one still open at once, since the platform does not resend. Where the reason holds no answer to a leg's cancel, the step says so instead, because the site cannot tell a lost cancel from one the broker may still act on: where the site shows any leg of the pair fully filled, leave the rest to fill and take no step, and otherwise cancel each one still open at once. That covers a leg the journal holds `CancelSent`. Where the reason names the legs from a read taken before the cancel, it also covers one whose cancel came back `CancelSent`, ended in a halt or an error, or met an outage after the broker's call. Some of those halts and errors come before the broker's call, and counting them errs toward cancelling. The rule names only final statuses, because every broker uses those while its live ones differ. The platform's cancel cutoff in UTC follows. The step goes first, so the reason opens with it however many orders the plan holds. A one-order plan, a pair the journal holds whole, and a pair with no leg that may still be working get no step. Each leg follows, by client order id, side, shares, instrument, state and broker id. A plan of this decision that another writer journaled, and that is not this stage's, halts the stage before anything is asked, with an alarm naming both plans. A send stage that finds another call's claim cancels nothing, because that call may still be sending. Once that call's runner is gone, the takeover of its stage cancels the lone leg, as [Who takes over a dead send stage](../design.md#rule-9-fifth-item-who-takes-over-a-dead-send-stage) says. Before it plans, the stage halts on any order whose cancel is still `CancelSent`, naming its broker id, because the book counts such an order as one that will fill. The stage's result holds a halt or the decision's outcome, never both, and the outcome names each order's end state, each strategy's end and each part of a position no order of the account's share step can trade.

#### Send, once per order

Each order goes through the order path alone, and the journal gains a line before the broker hears anything. The first step that fails decides what becomes of the order.

1. Take the account's lease, as [The account's lease, around each submit](#the-accounts-lease-around-each-submit) says. A lease another handler holds ends the order here with nothing journaled, and the send stage journals it `Abandoned` and halts the decision with the holder named.
2. View the journal, find the order in its plan, a `decision` or a `close` entry, and read the hard caps afresh. An order in no plan, of a decision that is not the journal's newest, whose book an `outside_fill` moved after the decision's read of the broker, on an account with a fill journaled in dispute after that read, or off the account's share step, halts here with nothing journaled. One that has an entry already is not sent again, and one left `Intended` or `Approved` halts, and the next decision's recover journals it `Abandoned`, as [How recover settles an unfinished plan](#how-recover-settles-an-unfinished-plan) says.
3. Journal the intent. A number another writer took starts the order over, at most five times.
4. Check the kill switch, the halts, this decision's send result, the strategy's switch and the age of the newest match record.
5. Read the snapshot, the constraints and the valuation, and halt unless each is the file the plan was made from.
6. View the journal a second time, so the risk gate sees every order already approved, and then read the loss stop. Then read the clock once, judged, and check the order's last moment on that reading: its market-on-close cutoff or its session's close.
7. Ask the risk gate at that same reading's time, and journal its answer. A quote it marked ends the order's last moment sooner, where the quote reaches its maximum age first. A refusal ends the order there. One that read a loss past its stop, or a loss stop that stands or cannot be read, halts the decision too. An order of the close after a broker's trade goes past the first two, as [Which orders a stop refuses](#which-orders-a-stop-refuses) says.
8. Check the order's last moment again, on a judged reading. Then check that neither breaker is open, through `Breakers.refusing`, which makes no probe, so a breaker that opened partway through the plan stops its later orders. Then journal that it is sending.
9. Make the checks in the table below, on a third view. On a pass that reached the lease's renewal on time, read the broker's clock right after check 5, the lease's renewal, and before check 8, store the read under the order's own key, and check that the broker's time lies within the platform's send and receive times, widened by 2 seconds on each side, as [The broker's clock before each new order](#the-brokers-clock-before-each-new-order) says. A pass in which any read had to be tried again, or that took longer than 5 seconds with the broker's read included, is made again whole.
10. Send, with the order's client order id.
11. Journal the broker's answer: the ack, the rejection, or the order's doubt. An answer that proves nothing was sent journals the order `Abandoned` and halts the decision.
12. Release the lease by a conditional rewrite that clears its holder, whatever ended the send, so another instance's cancels wait for at most one order.

A fault in steps 4 to 9 journals the order `Abandoned`. The exceptions are an order another writer has moved, which is left as it is, an `Abandoned` that loses its number six times, a store that takes no entry, where the halt names what the journal last showed, and an error the path does not expect, which may leave the order in the state its last stored entry gives it. Once a `sending` may be stored, an `Abandoned` the store does not take is kept and tried again before the next send. An entry the store does not answer for is sent again unchanged. Each try of the `sending` and a check at the submit ends by the order's last moment, and each try of the `verdict` by its cutoff or close, and the order is stopped there however long another read took.

**Table:** The eight checks made right before the broker call

| Check | What it reads | Passes when |
| --- | --- | --- |
| 1 | The kill switch | It is absent |
| 2 | The order's strategy | It is not switched off, no halt of its is stored, and the newest match record is not too old |
| 3 | The run's and the account's halts, and the plan's lease | No halt is stored, and the lease says the run is running, once [#11](https://github.com/l3a0/ithildin-runtime/issues/11) builds it |
| 4 | The decision's own send result | It is still empty |
| 5 | The account's lease | It still carries this handler's own last tag, which a rewrite on that tag proves and which moves its expiry a period on |
| 6 | The loss stop | None has fired, and its state can be read. For an order its close entry covers, its state can be read and this process holds no firing the journal lacks |
| 7 | The hard caps | Their limits are the ones the gate was handed |
| 8 | One judged reading of the clock, and the order's last moment: its market-on-close cutoff or its session's close, or the moment a quote the gate marked reaches its written maximum age where that is sooner | The reading is within the clock's bound, and the moment has not passed |

Any check that fails journals the order `Abandoned` and halts the decision. The exception is check 2, where the strategy is switched off or halted, or the match record is too old. That abandons the strategy's orders, and it halts the decision only where an order of that strategy's plan has already reached the broker. A switch-off or a halt leaves the account's other strategies sending, while an old record stops each of them the same way. The checks on the strategy are read after every other blob, so a switch hides no halt that a blob read ahead of it would give. Until the two leases are read, no mode but a backtest may run, as [Which modes build a broker](#which-modes-build-a-broker) says. An order under a valid close entry reads these checks as [What is checked right before a broker call](../design.md#rule-9-fourth-item-what-is-checked-right-before-a-broker-call) says.

Every reading of the clock that checks an order's last moment or hands the gate its `now` is judged against the time servers before its time is used. The lease's take and renewal and each entry's time stamp read the clock unjudged. A reading past its bound journals the order `Abandoned`, with each server's offset, error and age in its reason, and halts the decision. It writes no `quote_aged` hold, unlike a quote that aged past the order's last moment, because a clock gone wrong says nothing about the quote. On shadow and paper the next decision on a good clock goes on. On live the hold every halt waits on from [#11](https://github.com/l3a0/ithildin-runtime/issues/11) applies to it as to any other, as [a halt is final for its decision](../design.md#rule-7-a-halt-is-final-for-its-decision) says.

#### The broker's clock before each new order

No new order goes out on a clock the broker has not vouched for just before it, because a clock running slow reads a passed cutoff as still open. `OrderPath` makes the comparison on the pass of checks that comes right before the broker's call, after the order's `sending` entry and the lease's renewal. So the read's own storing, each of its calls retried up to its deadline, is the only store work between the read and the call, and a pause of the VM during that storing is the one stretch no check sees. A pause that starts after an earlier read would stop the monotonic clock too, so no other check would see it. The path makes the comparison in four steps, so it covers the send stage and the contract suite's run alike.

1. **Read the broker's clock.** Alpaca's adapter asks `GET /v2/clock`, notes the platform's time just before the request leaves, after any wait for a token of the request budget, and measures the round trip on the monotonic clock, which a step of the wall clock does not move. The simulated broker answers with the platform's own clock, so shadow's comparison reads no offset.
2. **Store the read before judging it.** The caller hands the path what stores it: the send stage stores it under its decision as `clock-<order>-<n>.json` and lists it in its result, and the contract suite's run stores it beside its own records. A path with nothing to store the read stops the order before its `sending` entry. A read that is not stored journals the order `Abandoned` and halts the decision. A store that stopped answering pages once, and the order is journaled `Abandoned` and a pair's other leg cancelled wherever the journal still answers. Where the journal is down with it, nothing more is written, and the send stage's halt pages once more, with a reason that names each leg and the step at the broker.
3. **Judge it.** The broker's time passes where it lies between the platform's send and receive times, widened by 2 seconds on each side, `core.BROKER_TOLERANCE`. Each read records its offset, the broker's time less the middle of the round trip, which [Read the broker's clock offsets on paper](../what-a-person-runs.md#read-the-brokers-clock-offsets-on-paper) reads before paper is left.
4. **Stop on a fault.** A time outside the window journals the order `Abandoned` as a `ClockFault`, with no `quote_aged` hold, and the stage's end abandons the orders not yet sent. A read that fails journals the order `Abandoned` and halts the decision, which pages as any stored halt does. A read that takes the pass past 5 seconds makes the pass again whole, with a read of its own, so a kill switch pulled during a slow read stops the order. Neither stops the cancel that keeps a pair whole nor the kill switch's pass, which never read the broker's clock.

A replay judges each order's stored read as the run did, so a decision that halted on the broker's clock halts again in its replay. A send result of a format before 3, `core.CLOCK_FORMAT`, compared no clock, and its replay compares none. A later decision where an order shadow journaled as `sending` has no read listed is not replayed, and that includes an order whose read failed or was not stored. A read past the last one stored is for an order shadow never journaled as `sending`, and answers with the replay's own clock, since the comparison already reads that order as a difference.

A cancel the plan asks for takes the same shape, as the sequence diagram above shows: take the lease, journal the cancel, check, call the broker, journal the outcome and release the lease.

#### The account's lease, around each submit

`execution/lease.py` holds the account's lease, and `OrderPath.send` holds it for one order, from before its first view of the order until the send ends, with its answer, its doubt or only its `sending` journaled. The rules are design.md's [Who may send, the account's lease](../design.md#rule-9-who-may-send-the-accounts-lease), and the sequence of a take, a renewal refused and a takeover is drawn in [Alarms on leases and takeover](../halts-and-drills.md#alarms-on-leases-and-takeover). `OrderPath.cancel` holds it the same way for one cancel, as [A cancel, once per leg](#a-cancel-once-per-leg) says. A send goes through six steps.

1. **Read the journal, then the lease.** That order keeps a first use apart from a lost lease. A lease that is absent while the journal holds a `sending` or a `cancel` entry halts new orders and pages, and its one halt, an `AbsentHalt` of format 1 that holds the `HaltRecord`, is stored at `accounts/<account>/halts/execution-lease_absent-<t>-<n>.json`, where `n` is the journal's newest entry and `t` the newest `sending`'s or `cancel`'s time, so two handlers that find it raise one halt. A lease absent from a journal with neither is a first use, and the take creates it. A cancel that finds the lease absent stores that halt first, then creates the lease with its takeover owed and goes on, so the takeover of step 3 runs before it acts.
2. **Take it.** A free lease, or one whose holder's expiry is more than 5 seconds past, is rewritten on the tag that was read, naming this handler, with an expiry 30 seconds on. So is a lease at exactly the tag this process kept, the newest whose release the store did not answer, as `AccountLease.release` says, whatever its expiry, since no other handler wrote it since, and it owes a takeover only where it carries `owed`. A lease another handler holds ends the order with nothing journaled by the path, the send stage journals it `Abandoned`, and the decision halts with the holder named. Only the kill switch's pass waits on a held lease, as [Who may send](../design.md#rule-9-who-may-send-the-accounts-lease) says, and a send's waiting is [#877](https://github.com/l3a0/ithildin-runtime/issues/877)'s.
3. **Take it over, where the take owes that.** A take of an expired lease at any tag but the one this process kept, or of any lease it takes whose `owed` is set, reads the broker's order list from the oldest `sending` still `Sending` or `InDoubt`, less 60 seconds, stores it at `runs/<deployment>/<run>/execution/takeovers/<UTC time>.json`, and journals a `takeover` entry naming it and each such order the list omits. It alarms, then clears `owed`, so a journaled takeover alarms even where that rewrite fails. A step that fails halts new orders, and `owed` stays set, or the lease expires into a takeover, so the next take does the takeover again. Where another handler rewrote the lease before the rewrite that clears `owed`, the halt says this handler's entry stands and the handler that took the lease over journals a takeover of its own if it has not already, and no release is tried, so that halt is the one page. The one exception is the rewrite that clears `owed` finding the lease gone: the entry stands journaled, and the next take halts on the lease as absent where the journal holds a `sending`, and otherwise starts it anew. A list that did not come whole is named by a `read` entry under `execution/unjudged`, because a row it holds keeps an order in doubt from being given up, as [An order the broker once showed is never given up](#an-order-the-broker-once-showed-is-never-given-up) says. A list whose own entry was not journaled is named only by that halt's reason and its alarm.
4. **Renew it at the fifth check.** Right before the broker call the lease is rewritten on this handler's own last tag, a period ahead. A rewrite the store refuses, because another handler took the lease over, because a write of this handler's own landed with its answer lost, because the lease is gone from its key, or because the store did not answer, fails the check, so the order is journaled `Abandoned` and nothing is sent. No thread renews the lease on a clock, because a send holds it for one order and each step before the call has a deadline of its own.
5. **Journal the answer.** An order a takeover named late can never be journaled `Acknowledged`, because the fold refuses its `ack`. That holds for the older holder's own answer, for a lookup's match and for any other writer.
6. **Release it.** A rewrite on this handler's own last tag clears the holder, whatever ended the send, and keeps `owed` as it found it. The two branches of step 3 where the rewrite that clears `owed` finds the lease gone or rewritten by another handler leave nothing to release, so none is tried. A lease another handler took over meanwhile is left alone. A release the store refused or did not answer pages. Where the store did not answer, the process may keep its tag for step 2, as `AccountLease.release` says. A restart forgets it.

#### A cancel, once per leg

`OrderPath.cancel` is the one path a cancel takes, as `OrderPath.send` is for a submit. It cancels an order the journal holds `Acknowledged` or `PartlyFilled`, by the broker's order id, and never sends a second cancel of an order whose cancel is pending, nor while a `row_cancel` of its broker id is pending, which the fold refuses too. A caller may also hand it a rule that can rule a cancel out, which the kill switch's pass does for its limit of 3 cancels an order in one pull, and an order the rule rules out gets none, with nothing journaled. It goes through five steps, and the rule is asked on the journal read under the lease, after step 1.

1. **Take the account's lease**, as a send does. A lease another handler holds halts naming the holder, and nothing is sent. A lease that is absent stores its halt, and the cancel goes on, as step 1 of the lease's steps above says. A takeover that fails while the lease is still this handler's pages and stops no cancel.
2. **Journal the `cancel` entry.** It names the client order id, the broker's order id, the attempt and the entry that caused the cancel, which for a pair is the failing leg's newest entry. A store that does not take it sends nothing, and the leg stays `Acknowledged` or `PartlyFilled`, so the page carries the step for a person.
3. **Renew the lease** right before the broker's call. A renewal that fails journals a `cancel_answer` saying the cancel was not sent, halts, and sends nothing. The order stays `CancelSent`, so the supervisor's deadline pages while the leg may still be working.
4. **Call the broker's cancel, and journal the answer.** The broker's copy of the order decides the entry, as [What becomes of an order after its cancel](#what-becomes-of-an-order-after-its-cancel) says.
5. **Look a lost answer up once**, by the broker's order id. The lookup is stored as it came before it is judged, under the same rule as the cancel's own answer, and the cancel is not sent again, except by the kill switch's pass, which sends it again in the same call, under the same lease and within its limit, where the lookup's stored copy shows the order working with no cancel pending. Then the lease is released.

No cutoff, kill switch, stored halt, loss stop or off switch stops a cancel, and a failure to store what the account still owes its journal joins what the cancel says rather than stopping it. The account's clock still stamps each entry, so a clock that raises before the `cancel` entry stops the cancel, because no cancel goes out unjournaled. An order already `CancelSent` sends nothing, and [#273](https://github.com/l3a0/ithildin-runtime/issues/273) builds the resend.

#### Finish, once per decision

1. **Check every leg.** Each order of a close after a broker's trade stands alone, so what follows is about the orders of a `decision` entry. Where a leg failed while another of its strategy was accepted, execution settles a partner left in doubt once, by the broker's order list and a lookup by the broker's id. A partner that settle finds accepted leaves the pair whole. Otherwise execution cancels each accepted leg, journaling each cancel first, and looks a cancel whose answer is lost up once and never sends it again. The cancel of a leg whose plan cancel was stopped after its partner's was confirmed is [#272](https://github.com/l3a0/ithildin-runtime/issues/272)'s.
2. **Store the send's outcome** and execution's send result.
3. **Read each job's age, then ping.** Monitoring reads the age of the jobs that run apart from a decision, the daily report first and [the check for a lone leg](#the-check-for-a-lone-leg) among them, and pages on one past its bound, as [Faults are expected](../design.md#faults-are-expected-and-the-platform-checks-itself-while-it-runs) says. It pings the heartbeat service last, so a decision that dies or hangs never pings.

### What the sync thread does between decisions

A market order is journaled `Acknowledged`, and becomes `Filled` only when something reads the broker's fills. Recover, the send stage and the read after the close read them, so without more a decision's fill would reach the journal at the next decision's recover. The outcome match judges a day order within minutes of its decision, so execution's worker runs a sync thread that reads the fills about once a minute between decisions, as entry 3 of [2026-12-08](../design.md#2026-12-08) records. `execution/sync_thread.py` builds it. `OrderPath` is the only holder of a broker, so the thread lives in execution's worker, beside the receive loop, as execution's start does. The loop's only handler in execution is the kill switch's, so the thread has none. A backtest runs no pass, because its wall clock is past every session's close.

#### When a pass runs

The thread starts once the loop has started, and runs a pass at once, then waits a minute. It wakes at once when its own worker stores a send result, so the fill of that decision's order reaches the journal within one pass. A decision another instance took over is caught by the next minute's pass.

A pass reads the newest decision whose time has passed, and journals only between that decision's send result and the next decision, or the session's close after its last. Each bound has a reader that halts on an entry written across it.

1. **Before the send result.** The send stage halts on an entry written between recover's book and its own read of the broker, unless it is a `read`, an entry of the loss stop, a person's entry other than an `outside_fill`, a contract-suite run's `suite_end`, a breaker's `breaker_release`, or a registered sample's `sample_ended`, none of which moves the book. A person's entry includes a sample's `sample_opened`. An `outside_fill` moves it, so one that lands there halts the decision.
2. **After the next decision.** The replay copies shadow's journal only up to the decision's time, so a fill journaled after it would move shadow's read and not the replay's.
3. **From the close.** The read after the close compares the book with the broker, and a difference halts and pages.

So a pass holds three limits. Every write but a lookup's own two entries and a breaker's release starts and ends before the next decision, a write that retries for its 20 seconds and overruns by one try included.

1. **It starts only where 4 minutes remain** before the next decision or the close. Four minutes is `PASS_LIMIT`, the longest a pass's reads and writes run at their limits, counted on the process's monotonic clock from the pass's start.
2. **No write to the journal and no lookup starts within a minute** of the next decision or the close.
3. **No write starts where it could end past those 4 minutes, and a lookup starts only where 260 seconds remain** before the next decision or the close. A lookup of an order the broker no longer lists comes after every fill is journaled, and takes up to 260 seconds at its limits, so the 4 minutes do not apply to it.

A pass that meets a bound stops there, and the next reader reads the rest. The price of the third limit is two things.

1. A pass that looks up orders on a slow broker can run past 6 minutes, and pages under the alarm below while it does.
2. A lookup's own two entries, its `read` and the entry of its end, try again with no check of the time when another writer takes their number, so one may land just after the next decision. Each entry still claims its own number, so the journal holds it once.

The other write that may end past the next decision is a breaker's `breaker_release` entry, which a pass's probe writes. It too tries again with no check of the time when another writer takes its number, so it can land just after the next decision. It moves no book, and the send stage's check for another writer's entries lets it through.

**Table:** The sync thread's times around one decision of the drill strategy, on a full December day

| When | UTC | What happens |
| --- | --- | --- |
| close−20 | 20:40 | The decision. Recover, then the send stage, which stores the send result |
| Right after the send result | about 20:41 | The worker wakes the thread, and its pass journals any fill already posted |
| Each minute after | 20:42 onward | A pass reads the broker again, and writes nothing where nothing is new but a pull of the kill switch still owed |
| close−4 | 20:56 | The last pass that may start, 4 minutes before the close |
| close | 21:00 | No pass starts from here until the run ends |

#### What one pass does

The figure below is a C4 dynamic diagram of one pass that finds a fill.

```mermaid
sequenceDiagram
    autonumber
    participant Recv as Receive loop
    participant Sync as Sync thread
    participant Store as S3 store and journal
    participant Broker as Broker
    Recv->>Sync: wakes it once the send result is stored
    Sync->>Store: reads the send result and the journal
    Sync->>Broker: reads positions, open orders, cash, records and fills
    Sync->>Store: reads the journal again after the broker
    Note over Sync: stops here, writing nothing but a pull still owed, where the read holds nothing new
    Sync->>Store: stores the broker's answer under execution/sync
    Sync->>Store: journals a read entry that names the stored answer
    Sync->>Store: journals the fill
```

1. **It meets the breakers first**, once it has found its decision and has time to end before the next one, and before it reads the send result. An open breaker refuses the pass, or makes its one probe once the 60-second hold has passed, which on paper builds a broker and so reads the broker key. A refused pass writes nothing more and counts as finished, and it asks no question about a hold, which only recover and the send stage do.
2. **It skips while no pass may run**: before a decision's send result is stored, near the next decision, from the close, or while any order is `Sending` or `InDoubt`, which the journal could neither map a broker row to nor keep as unmatched.
3. **It builds its broker** from the lenient builder the kill switch uses, so a drill's faults blob that shadow refuses does not also stop it. On paper that reads the broker key once a pass.
4. **It reads the broker** from the time the journal gives the next recover, and reads the journal after the broker, so a cancel the kill switch journals between the two does not halt it.
5. **It writes nothing where nothing is new.** It stores the broker's answer and journals its `read` entry only where a record, a fill or an open order is new to the journal, or an order the journal holds at the broker is gone from the broker's list. It looks up no `CancelSent` order and no cancel by the broker's id, whose cancels keep their own deadline, and which recover, the kill switch's pass and execution's start look up. An account on hold looks nothing up, so there only a new record, fill or open order counts. A quiet pass leaves no file and no entry, beyond a pull of the kill switch still owed, as [The session account check](../design.md#the-session-account-check) says for an order or fill the platform did not send, and the next pass reads again from the same time.
6. **It journals what is new** through the same code recover runs, `journal_read`, and compares no holdings, because a fill can post before the broker's position catches up. Its answers are stored under `execution/sync`, each named by the pass's time, so the replay counts none of its lookups as a decision's own.

Two instances run all day on shadow and paper, so two threads run at once. They journal nothing twice, because a writer that finds an entry's number taken reads the journal again, and a lookup that finds its answer held journals nothing more. The price on paper is about one read of the broker key a minute for each instance, between a decision's send result and close−4, which is under 390 a session. Each pass makes five reads of the broker, so the two instances make about 10 calls a minute, and up to 15 in a minute when a send result wakes a thread beside its minute's pass. A lookup of each journaled order the broker no longer lists adds one more. Alpaca [allows 200 requests a minute](https://alpaca.markets/support/usage-limit-api-calls) for each account, and [How the broker's rate limit is shared](05-building-blocks.md#how-the-brokers-rate-limit-is-shared) gives each instance's share.

#### When a pass halts

A pass's halt halts no run. A hold the pass journals, such as an unmatched entry, holds the account as it does under recover. The pass sends no page of its own for it. The next recover meets the hold and halts that decision, and the read after the close meets it too, and each of those pages.

Any other halt counts as a pass that did not finish, such as these three.

1. **A fill in dispute.** The pass journals the `disputed_fill` it found, and every reader of the book halts on it until a person's `clear` of its entry releases it, as [End a fill in dispute](../what-a-person-runs.md#end-a-fill-in-dispute) says. A pass past a released one goes on as if it were not there.
2. **A broker or a store that did not answer.** The pass stores and journals nothing more, and the next pass reads again, even where an earlier lookup of the same pass stored its answer.
3. **A lookup whose own stored answer halts it**, such as one that says cancelled where the journal holds no cancel of the platform's. Each later pass of that decision's span halts on it and writes nothing, so the journal does not gain the same lookup each minute. The next recover meets it and halts that decision. An answer that shows more shares filled than the journal holds, on the order's side and within its size, may only be ahead of the broker's fills. So the first such halt at a decision leaves the next pass free to read again, and a second stops the writes the same way. Any other answer stops them at once, such as one with fewer shares filled, since no wait explains it. The thread keeps this in memory, so an instance started again looks the order up once more before its writes stop, or twice more where the answer is ahead.

The loop's ticker checks, each second, when the thread last finished a pass. Past 6 minutes, which is a minute's wait, a pass at its 4 minutes and a minute to spare, it pages under the row "Execution's sync thread has finished no pass for 6 minutes" in [Alarms on a fill and a quote](../halts-and-drills.md#alarms-on-a-fill-and-a-quote). A pass that skips, finds nothing new, stops near the next decision, is refused by a breaker, or halts only on a hold already journaled has finished. A pass that skips or finds nothing new but meets the store's outage, or its own limit, on a pull still owed has not, since its halt is that outage or that limit, which names the pull. The reason names one of three causes.

1. **A pass still running**, once it has run its 4 minutes or where no pass halted before it. The reason gives how long it has run, and says one still running past the next decision or the close is likely stuck.
2. **The last pass's halt**, the thread's own death included, where no pass is running or the one running is younger than 4 minutes.
3. **No pass running**, where no pass has halted either, so the thread may have stopped or never started.

A thread that died writes its traceback to the host's journal. For a stuck pass or a dead thread the reason gives one step: a restart of that instance's execution unit, but only before the close and once the send result of the latest decision whose time has passed is stored, so the restart stops no send. After the close nothing is restarted, because the read after the close journals the fills. [Restart an execution instance whose sync thread stopped](../what-a-person-runs.md#restart-an-execution-instance-whose-sync-thread-stopped) gives the steps.

A hung process is the host's watchdog's, which kills a worker whose heartbeat is 30 seconds old. Once the loop ends nothing beats, so the worker waits for the thread at most 10 seconds, well inside the watchdog's 30, before its last settle. A pass still running then starts no further step, and an entry of the settle and one of the pass never share a number.

The window [#585](https://github.com/l3a0/ithildin-runtime/issues/585) gives the outcome match counts 5 minutes from the later of the decision's last acknowledgement and the time the store stored its send result, so it starts no earlier than the stored result. The thread wakes once its worker's write of that result returns, and every fill is journaled before any lookup, so a pass journals the fill within its 4 minutes, inside the window. `tests/test_sync_thread.py` pins that the pass's limit stays under the window.

#### The check for a lone leg

A pair whose first leg filled and whose second did not leaves an exposure its decision never asked for. The read after the close looks for one, but it judges none where it halts. So each execution instance runs a second check about once a minute, `LoneLegCheck` in `execution/lone_leg.py`, on a thread of its own from its start until its end. An instance that came up halted past its restarts serves the kill switch alone and runs none. It runs whether or not a halt holds the account. It asks the broker nothing, writes nothing to the journal, halts nothing and sends no order.

1. **It pages a strategy with no written time.** Each strategy that lists two or more instruments writes how long a lone leg may stand, as `page_after_minutes` under `[lone_leg]` in its file. One without it pages at each decision.
2. **It reads the journal**, and finds each pair whose legs have not filled the same share of what they asked. It judges the decisions of the latest session to have opened, so before the open it judges the session before. It also judges an older pair with a fill that reached the platform 20 minutes or more after the last close before that session, since the check of its own session may have ended by then.
3. **It pages a pair still lone at its written time**, counted from the first fill, whose time is the broker's own or the platform's read of it, whichever is earlier. A restart or a later fill does not start that time again. A pair whose strategy writes no time, or is no longer traded as a pair, pages at 20 minutes. A pair already past its time when its first fill is read waits one more minute, because the journal takes its two fills one after the other. That wait counts from the first fill alone, so a pair whose last fills are read late, some time after its first, can page once with nothing wrong in the moment between them.
4. **It stores a `LoneLegRun`** under the run about every 5 minutes, `LONE_LEG_EVERY`. A run that could not read the journal stores none.

Its calls of the store count on no breaker, because a breaker that opens refuses new orders, and this check may stop none. A call the store refuses pages nothing by itself. The error goes to the host's journal, the next run tries again, and monitoring's alarm below says when the check has gone silent. The check shares the process's one reading of the journal with the other threads, so a stage can wait behind one slow call of its.

**Table:** What bounds the written time

| Bound | Minutes | What sets it |
| --- | --- | --- |
| A fill at the close reaches the journal, at the latest | a little over 10 | The standby instance reads after the close 10 minutes past it |
| The time each tracked strategy writes | 15 | This page proposes it, for [#920](https://github.com/l3a0/ithildin-runtime/issues/920) |
| The longest time a strategy may write | 20 | It comes due before the run can stop, 30 minutes past the close |

##### When a lone leg pages more than once

Each execution process raises the alarm once. Two instances raise it within a minute or so of each other, and the phone gets one page, because the host's forwarder holds a repeat of a cause back. A process that starts before the next open pages a pair that still stands again, and so does one started during the next session where a fill of the pair was read late. The read after the close pages the same pair too where it found it. So a page in the morning can be about the session before, and its reason names the decision. The check judges each decision's own orders alone, so such a page can also name a leg that a later decision has traded since.

##### What the check cannot see

The check sees only the fills the journal holds. A partner in doubt makes the sync thread's passes skip, and a broker that does not answer leaves nothing to journal, so a fill can wait outside the journal past its written time. The order in doubt and the halted read after the close each page on their own, and the check judges the pair once a later read journals the fill.

The written time says how soon a page comes, and caps no exposure. What a lone leg may lose, and an order that would act on one, are [#124](https://github.com/l3a0/ithildin-runtime/issues/124)'s.

##### How monitoring knows the check ran

Monitoring reads the check's records at each decision and ping-only entry, and pages in two cases.

1. **The run's own newest record is older than 15 minutes**, `LONE_LEG_BOUND`, or is missing or unreadable.
2. **The session before's newest record is older than 20 minutes past its close**, the latest a leg filled at the close can come due. On a full day no entry comes after the close, so the next session's first entry judges whether the check outlasted it. It looks back one session, and the dead-man check pages a session in which monitoring did not run. A session with no record at all is not judged again, since its own entries paged that.

One instance's record answers for both instances. The price of the second case is that a check that stopped after the last decision pages at the next session's first entry, up to a day later, or on Monday for one that stopped on Friday.

### After the close

Once the send stage has a result for a session's last decision, the day ends in five steps. Execution's stage `execution/close` takes the first two, monitoring's stage `monitoring/report` the third, and the supervisor the last two.

1. Execution waits for the session's close and five minutes more, `READ_AFTER` in `execution/close.py`, so the closing auction's fills have posted. Every execution instance waits, so each then claims the decision at `execution/close/claim.json`, and one alone reads. Another waits a handoff more and returns the stored result, reading and paging nothing, as [How a component learns of a change](../design.md#how-a-component-learns-of-a-change) says. The instance that holds the claim checks the day against the broker in four parts.

   1. It reads the day's fills and the broker's positions, open orders, cash and records, as recover reads them.
   2. It journals what it finds as recover does: each fill, each record on the closed list as an outside entry, and anything the platform did not send as unmatched, which holds the account and pulls its kill switch under `outside-<n>`, as [Orders the platform did not send](../design.md#orders-the-platform-did-not-send) says.
   3. It reconciles, with each late order a takeover of the lease named.
   4. It reads the account's settings, stores them as `settings.json`, and judges them as recover does. A difference halts and pages, and holds nothing, as every halt of this read does.

   It sorts nothing, because the sort waits for [#306](https://github.com/l3a0/ithildin-runtime/issues/306), which is deferred until the Live step. A lone leg in one decision's legs pages and halts nothing, and a read that halts judges none and says so. Each closing strategy that still holds something pages too, and halts nothing. That is one check at the close. [The check for a lone leg](#the-check-for-a-lone-leg) is the other, which pages whether or not a halt holds. A difference halts and pages with its reason, and holds nothing there, as the owner ruled on 2026-12-01, because the next recover reads the same fills before any order and holds the account where the difference still stands.

2. Execution stores `after_close.json`, naming each order the session's decisions and closes planned as settled or still open, and then the stage's result.
3. Monitoring reads that result, a halt included, and writes the session's daily report once, under `monitoring/report/`. It shows the reconciliation the read found, or the reason the read halted, and five figures it reads from the account's journal and the session's last decision's stored inputs, as `monitoring/report.py` lists them. A part it cannot read shows as missing and pages, except a figure missing by construction on a backtest or shadow, and its own halt pages too, since monitoring's stage never reads this row's result. It also compares the journal's checkpoints with the entries, and pages what differs, as [How the daily report checks each checkpoint](08-crosscutting-concepts.md#how-the-daily-report-checks-each-checkpoint) says. Each later entry reads whether the report was written, as [What a missing daily report pages](#what-a-missing-daily-report-pages) says.
4. The supervisor's outcome match judges each request of the session once it leaves flight, thirty minutes after the close for an order on the close, or thirty minutes after the next session's close for one the broker still holds working, as [The outcome match and the retiring check](#the-outcome-match-and-the-retiring-check) says. On shadow an order on the close is still working here, and the evening step after marketlake's sweep fills it, as [After the sweep, on shadow](#after-the-sweep-on-shadow) says.
5. The supervisor stores the run's stop once every stage, these two and the comparison with a replay of the same day included, has a result for every decision, every blob a stored halt names is stored, the run's end has passed, monitoring has recorded each ping-only entry, the outcome match has run at or after thirty minutes past the close, and the retiring check has judged the session of each strategy with a sample, as design.md's [Who stores the stop, and when](../design.md#who-stores-the-stop-and-when) says.

At a session's other decisions the stage reads nothing and stores its result at once, since the session's last decision reads. Recover's row follows this stage within a plan, so in a backtest a later session's first read of the broker comes after it. Nothing makes that session wait for the daily report, so its entries can be in the journal before the report reads it. The report therefore counts no entry built at or after the first decision of a later session of the plan. In shadow, paper and live a run is one session, and the next one starts the next morning, after this run's stop or its stall an hour after the close. Monitoring's own stage reads none of its results, so no decision's ping waits for the close, and the daily report reads them in a row of its own. A read that halts still lets the stop be stored, as [When the read after the close goes wrong](#when-the-read-after-the-close-goes-wrong) says, unless its halt names a blob storage does not hold.

### After the sweep, on shadow

Shadow's broker is the simulator a backtest runs, so its fills must equal the backtest's. The simulator fills an order on the close at the session's official close, which it reads from a stored snapshot. The run's last snapshot is taken before the close, and marketlake stores the session's daily bar only at its 18:30 New York sweep, so at the read after the close every order on the close is still working on shadow. Without a step of its own, the fill would wait for the next session's first decision, and a hold stored after the close could not be cleared until then.

So a timer on shadow's VM, `ithildin-after-sweep.timer`, starts `ithildin-after-sweep.service` every ten minutes of a weekday evening, from 18:40 to 21:40 New York time. The run has stopped by then, so the step reads only what storage holds and is safe to repeat. Each try counts as one more decision time of the run, at the try's own time. Its files sit under that time's folder, as every decision's do. One try runs three containers in order, each as its component's own user with its own credentials, on the image the run's pin names. `runtime/after_sweep.py` holds the step.

1. **Data reads at the try's time.** It reads marketlake's point-in-time view at that time, as every decision's data stage does, and stores the result and the snapshot under the try's folder. A halt its handler raises is stored as the decision's halted result, built and checked by the same code the receive loop uses. Once an earlier try's read after the close is stored without a halt, data reads nothing more that evening. A read that halted, such as on a store that did not answer, leaves the next try to read again. marketlake publishes that a session's daily bar is fetched at its 18:30 sweep ([l3a0/marketlake#962](https://github.com/l3a0/marketlake/issues/962)), and the snapshot holds the bar once it is readable. The last try is 21:40 because marketlake's evening upload can run past 20:00 on a night it retries, as its [README](https://github.com/l3a0/marketlake#readme) says. A bar not yet stored reads as stale, so the result is a halt, as at any decision. A repeat of the try reads the stored result and reads nothing again.
2. **Execution fills the order.** It runs the read after the close at the try's time, with the simulator reading the try's snapshot. The simulator fills each order on the close at the official close, stamped at the close, and the read journals the fill and reconciles as at the close. It runs only where the run's own read after the close has a result, an order on the close is still working, and the try's data result holds no halt. A data halt before the last try reads nothing and journals nothing, so the next try reads again. At the last try it reads all the same, so the missing price halts the read and pages once, and nothing is filled. The order stays working, and the next session's first recover fills it or halts on it, as before.
3. **The supervisor runs the match**, once an evening read has stored a result with no halt and no match record is newer than it. A read that halted, the last try's included, filled nothing, so no match runs after it. The match judges the decision the fill ended, so a hold stored after the close can be cleared that evening.

Besides the reasons the steps above give, these seven cases end a try having read nothing. Each says why on standard error, and none of them pages, the last try's included.

1. A day with no session, such as a holiday.
2. A run that stored no plan.
3. A VM that booted after the morning's pin step, as after a refresh that evening, which holds no pin. The unit's condition skips the try before any container starts, and the next session's first recover reads the fills.
4. A try that is not after the run's last decision.
5. A pin that names another release than the run's plan, as after a merge that evening, so the next session's first recover reads the fills on the release that made them.
6. An order on the close that is no longer working, as at every try after the one that filled it.
7. A deployment that is not shadow. Paper's and live's brokers end orders on the close themselves, so their VMs install no timer, and the step refuses to run where it is started by hand. A shadow on one machine, as in CI, installs no timer either, so there the next session's first recover fills the order.

One more case reads nothing and does page. Where nothing says what the deployment runs, its [strategy bundle](../design.md#where-a-strategy-comes-from) is refused, or the run's plan names other strategies than the step holds, the step ends with 6, so its unit fails and the host pages it. A skipped fill at the close then never passes in silence.

The step leaves the rule on [When a request leaves flight](#when-a-request-leaves-flight) as it is, in every mode: an order on the close the broker still holds working stays in flight to thirty minutes after the next session's close. On shadow the evening fill ends it the same evening.

The step has four prices.

1. Up to nineteen tries a weekday evening, each starting three containers. Data reads marketlake at each try until one fills, and each later try ends having read nothing. Nobody has measured what that costs the VM.
2. The forwarder runs only during the run, so an alarm the step writes, such as the last try's halt, needs a sender of its own. Each try ends by starting `ithildin-last-pages.service`, which pages the lines that wait and ends, as [What stops the units after the run's end](07-deployment.md#what-stops-the-units-after-the-runs-end) says. A line written in a try's last second can wait for the next try. After the last try nothing reads it, so it stays in the log store, while the halt it tells of is stored and holds the next session's start. A step that fails outright, a try past its 540-second limit included, pages at once through the unit's own failure handler, which needs no forwarder. A failure that repeats each try is paged once an hour.
3. Nothing in CI runs the timer, because CI's one machine has no lake or session to run it on. The tests run each step's code on CI's folders, and the first evening on shadow is the timer's first run. [Drill shadow's evening step](../what-a-person-runs.md#drill-shadows-evening-step) is the drill of both pages.
4. The fill reads the close as stored at the try. Where marketlake restates the bar later, the fill keeps the price it read, and the replay of the run shows the difference.

### What a missing daily report pages

Monitoring reads whether the daily report was written at each decision and each ping-only entry, before the ping, in `monitoring/jobs.py`.

1. **Which report is owed.** The latest session opened by the entry's time owes its report once its close has passed, as at an early close's ping-only entry. On a market holiday that is the session before the holiday. Otherwise the session before the entry's own owes. So the bound is one session, or the same day's ping-only entry after an early close, and a weekend, a holiday or a half day pages nothing.
2. **Where it looks.** In shadow, paper and live a run is one session keyed by its date, so monitoring reads that run's `plan.json` for its last decision and the report's result there, with no listing. A run with no `plan.json`, such as the day before a deployment's first session, owes nothing, since the dead-man check and the session-ready check already page a session that never started.
3. **What reads as missing.** No result, a halted one, one that names another decision or does not list the report once, or a report that is gone, whose bytes differ from what the result lists, or whose read the store does not answer.
4. **How it pages.** Once per cause in a run. A read of the plan or a question of the session table that fails pages as its own cause. Neither halts monitoring's stage or withholds the ping, apart from a push the channel refused, which withholds as every page does.

A backtest reads none of this, since its one run spans many sessions. The first session after a release that adds the report pages once for the session before, whose run wrote none. Monitoring's age check also reads the outcome match's newest record, as [The outcome match and the retiring check](#the-outcome-match-and-the-retiring-check) says.

The price of the report's row is that the supervisor's stop waits for it as for every stage. A report that hangs, or a halt the store will not take, leaves the run with no stop, so the stall alarm pages an hour after the close and the next session's start holds every strategy, which on live only the owner clears.

### The comparison with a replay of the same day

Paper's promotion holds a digest while a finished shadow session on it has a decision whose orders do not match what a replay of the same day emits, as [The rules that keep the environments apart](07-deployment.md#the-rules-that-keep-the-environments-apart) says. Monitoring's stage `monitoring/replay`, in `monitoring/replay.py`, records that comparison in a row after the send stage, which it reads. It works in four steps.

1. **It waits for the session's last decision.** At every other decision it stores an empty result at once, so the supervisor's stop waits for it as for every stage.
2. **It compares each decision of the session** from the results the run stored and the account's journal, which it reads once.
   1. A decision where the send stage halted and one of its inputs, data, recover, risk or portfolio construction, stored a halt is a match. The send stage plans only once it has read every input, and reading a halted one halts it, so neither the run nor a replay holds an order, and that input's halt explains the decision.
   2. Every other decision is replayed, as [How a decision is replayed](#how-a-decision-is-replayed) says, and then compared, as [What the comparison reads](#what-the-comparison-reads) says.
3. **It writes the result once**, under `runs/<deployment>/<run>/<decision>/monitoring/replay/`. The result names the session, the release digest the plan names, when the comparison started and ended, how long it took on the monotonic clock, which a stepped wall clock cannot shorten, how many decisions it replayed, and each decision's comparison with its reason. A redelivered event finds the first attempt's result and writes nothing new.
4. **It pages**, once per session, the decisions it did not compare, the decisions that differ from their replay with nothing to explain it, a comparison that took longer than half the hour from the close to the supervisor's stall, `REPLAY_SLOW_AFTER`, and a replay folder that nears its limit. It also pages its own halt, since monitoring's stage never reads this row's result. It switches no strategy off and writes no block record.

Shadow and paper both compare, with the same row, the same replay and the same result. They ask different questions of it. Shadow's asks whether a release may reach paper, so it compares plans, verdicts and halts, as [What the comparison reads](#what-the-comparison-reads) says. Paper's asks whether the orders paper sent are the ones the strategies give, so it compares orders, as [How paper's decisions are judged](#how-papers-decisions-are-judged) says. A backtest is its own replay, and live compares nothing until the Live step decides whether it should, so in those two modes the row stores an empty result at every decision.

A comparison that hangs, or a halt the store will not take, leaves the run with no stop, as a daily report's does.

#### How a decision is replayed

The replay runs the decision's stages again on what the run recorded, so a difference it finds is most often one in code rather than in the market. This section describes a shadow run. A replay of a paper run works the same way on paper's records, bucket and account. `runtime/replay.py` holds it, because it runs every stage and only `runtime` may put the modules together. The figure below is a C4 dynamic diagram of one replay.

```mermaid
sequenceDiagram
    autonumber
    participant Cmp as The comparison, monitoring/replay
    participant Rep as The replayer, runtime/replay.py
    participant S3 as Shadow's bucket
    participant Dir as The replay's own folder
    participant St as The replayed stages
    Cmp->>S3: reads the account's journal once
    Cmp->>Rep: hands over the decision's inputs and how to judge them
    Rep->>S3: reads the caps, the release blobs, data's files and the broker's answers
    Rep->>S3: reads the session's earlier recover results and the files of its valuation
    Rep->>Dir: writes the journal as it stood, the account's blobs and data's files
    Rep->>Dir: writes the earlier recover results and the files of the session's valuation
    Rep->>St: runs send and every stage it reads, in the stage table's order
    St->>Dir: write results and journal entries here alone
    Rep->>Cmp: hands the comparison the folder, each stage's halt and each broker call no stored answer met
    Cmp->>Dir: reads the replay's orders and verdicts
    Rep->>Dir: removes the folder
```

The replayer works in eight steps.

1. **A folder of its own.** It makes an empty folder for each attempt under monitoring's state directory, `/run/ithildin/state`, and first removes any folder an earlier attempt left. The container's root is read-only and its `/tmp` holds 16 MB, so the state mount is the one place it can write. That mount is memory, shared with every container on the VM, so the folder takes at most `REPLAY_LIMIT`, 64 MiB, counted in whole 4 KiB pages as the mount allocates them. Two replays at once, as `ithildin-monitoring@1` and `@2` can run after a restart, then hold at most 128 MiB of the VM's 4 GiB. A write past the limit, or any other fault of the folder itself such as a full mount, leaves the decision not compared. The folder copies the account's journal from its first entry, so the load the limit is measured in is the account's history: the folder grows with each decision the account has made. A replay that reaches the comparison with its folder past three quarters of the limit, `NEAR` in `monitoring/load.py`, pages once per session, the share at which every written limit counts as near. That page is the 1x alarm. The step to 10x it starts is configuration and infrastructure: a disk-backed mount of the replay's own, with a larger limit. The same page on that larger limit starts the rewrite's planning, for a replay that starts from a folded copy of the journal rather than its first entry. Either keeps the comparison's result, its format and its key. The folder is removed when the replay returns or raises, and a process killed before then leaves it for the next attempt to remove.
2. **Shadow's journal as it stood at the decision.** The folder takes every entry up to the first one built at or after the decision's time, as the entries' own bytes. That is every entry built before the decision while each entry's time follows the one before. Recover writes nothing before then, and every view folds from entry 1. So each decision starts from what shadow held, and neither a difference nor the replay's own acknowledgements carry into the next decision. The comparison reads the journal from S3 once a session and hands each decision its part.
3. **The account's own blobs.** Most blobs under `accounts/<account>/` hold today's state rather than the decision's, and monitoring's role reads only the caps and the release blobs there, so the folder holds four kinds alone.
   1. The owner's caps blob, `accounts/<account>/caps.json`, read from shadow's bucket and checked against the `caps_sha256` each of the decision's `verdict` entries names. A blob rewritten since leaves the decision not compared. The caps recover stores cannot stand in for it, because they leave out `release_needs_blob` and `holding_causes`, and without the first a clear in shadow's journal would release nothing in the replay.
   2. Each blob of the owner's that a `clear` or an `outside_fill` in the journal copy names, by its key under `accounts/<account>/releases/`, which names its SHA-256, checked against it. One that is not stored is skipped, since it releases and confirms nothing on shadow either, and one that cannot be read leaves the decision not compared.
   3. An off switch for each strategy the decision's `decision` entry names as off, and each strategy a `close` entry of the decision closes.
   4. A free account lease, with no holder and no takeover owed. Where the journal holds a `sending` or a `cancel` entry, an absent lease halts new orders, so every decision after shadow's first send would halt without it. A takeover shadow made is journaled and explains its difference.
4. **Data's result and its snapshot.** Each output data's result lists is checked against its SHA-256, and the snapshot against the one the `decision` entry names, or a `close` entry where a halt came before the `decision` entry, where shadow wrote either.
5. **Each stored read that can show an order in doubt.** Where the journal copy leaves an order `Sending` or `InDoubt`, recover may read back each stored read of the broker since its `sending` before it gives the order up. So the folder takes each of those files as it is stored and leaves out one that is missing. Recover checks each one it reads back against the SHA-256 the journal names, so a damaged file halts the replay's recover only where shadow's would read it. The price is that a file damaged after shadow gave the order up shows as a difference.
6. **What recover reads of the session's valuation.** A later decision of a session copies the valuation of the session's earliest decision that stored one, as [When the session's valuation is built](#when-the-sessions-valuation-is-built) says. So the replay copies, from shadow's run, each earlier decision's recover result up to that source, halted ones included, then the source's `valuation.json`, data's result and its snapshot. Storage reads a file only through the result that lists it, so each file goes with its result and is checked against the SHA-256 that result lists. The comparison lists the earlier decisions from the journal copy, by the rule recover reads. On shadow's run of 2026-12-07 a snapshot was 177,717 bytes and recover's result 1,490, so at the 18th of the 18 decisions a full session that [#578](https://github.com/l3a0/ithildin-runtime/issues/578) sets for the drill strategy, these copies take at most about 250 KiB in whole 4 KiB pages, under half of one percent of the folder's limit.
7. **The stages.** The replay runs the send stage and every stage it reads, at any remove: recover, then each model's stage, risk, portfolio construction and send, in the stage table's order. The table refuses a row listed before a stage it reads, so each stage runs after its inputs are stored, as it does on shadow. Recover's row comes ahead of the models' because a model may [read its holdings](05-building-blocks.md#a-model-may-read-its-own-strategys-holdings). The replay skips any other stage, and a stage the send stage reads that the replay has no handler for leaves the decision not compared.
   1. They run on the history clock with no time server, as test 1 of [#4](https://github.com/l3a0/ithildin-runtime/issues/4) runs them. That test is the replication of a known strategy traded through every stage, in `tests/support/trading.py`. So each stage reads the decision's own time and waits for nothing.
   2. The execution worker keeps the run's own mode, so each owner step its stages write names that environment's, and the check of the account's settings expects that environment's answers. It takes its broker through an explicit argument, `StoredBrokers`, which it accepts on shadow and paper alone. A backtest and live refuse it.
   3. That broker answers recover's five reads from the `account.json` its `read` entry names, its read of the account's settings from recover's `settings.json`, or with no settings where recover's result is of a format before the account check, the send stage's from the `broker-read-<n>.json` its sync used, and each lookup from the stage's `lookup-<n>.json`. It acknowledges each order it is sent and fills none. A call with no stored answer halts the stage that made it, and the replayer keeps the call beside that stage's name for the judgement.
   4. Each stage gets the row's own `report`, and the copies report between their reads, because the receive loop stops the heartbeat once a handler goes 30 seconds without reporting.
8. **The judgement.** The replayer hands the comparison the folder, each stage's halt, and each broker call no stored answer met, by stage, while the folder still exists. The comparison decides what an unanswered call means, as [Where shadow's send stage stopped before the broker answered it](#where-shadows-send-stage-stopped-before-the-broker-answered-it) says. The replayer hands it over so the comparison can read the replay's journal, and removes the folder after.

Nothing in the replay writes to shadow's bucket. The replayer reads that bucket through the store it is handed, and builds every writer over its own folder alone.

#### What the comparison reads

This section and the next give shadow's rules. The comparison reads each side's `decision` entry and `close` entries for the decision, and each order's `verdict` entry, since a plan is written before the gate is asked. It compares the orders of each strategy's close beside each other, and the decision's own orders apart from them. So a close on one side alone moves no order of the decision's plan to another place.

1. **The orders**, on all six of `OrderIntent`'s fields: `client_order_id`, `strategy`, `instrument`, the signed `qty`, `type` and `time_in_force`. Broker ids, times and sequence numbers are not compared.
2. **Each order's verdict**, passed or refused.
3. **Each replayed stage's halt.** A replayed stage that halts where shadow's same stage did not is a behaviour of the code, so the decision differs, with the halt as its reason, and the same holds the other way round. Where both sides halted, the stage differs where the two halts' words differ once three things are set aside: the times they read, a quote's age, and whether their alarm went out. Shadow reads the wall clock and sends alarms, and the replay reads the decision's own time and sends none, so those three differ between two halts with one cause. Any other pair differs, so a form of words this misses pages rather than reading as a match. The one exception is the replay's send halt on a broker call that shadow's send stage never made, which is set aside, as [Where shadow's send stage stopped before the broker answered it](#where-shadows-send-stage-stopped-before-the-broker-answered-it) says.

A decision with no difference is `matched`. A difference that a record of shadow's explains is `explained`, which counts as a match. The record must stand at the decision, meaning it was journaled no later than the earlier of the plan's next decision and the decision's session close, and not cleared by then. Each run of the comparison reads the journal once, right after the session's last decision's send result is stored, so for that decision a record journaled or cleared after the read and before the close goes unseen. A record a person cleared before the decision explains nothing, or one hold would explain every later difference. It must also be able to cause that difference, so each difference has a side: shadow stopped where the replay went on, the replay stopped where shadow went on, or both went on and planned differently, or a stage halted on both sides for different reasons. A side stopped where one of its stages halted alone, it planned fewer orders, or its gate refused or never judged an order the other side's gate passed. Each order and each verdict that differs is a difference of its own, and every one needs a record that explains it. A record in the journal reaches recover, risk, portfolio construction and the send stage. It also reaches the alpha stage of a strategy that [reads its holdings](05-building-blocks.md#a-model-may-read-its-own-strategys-holdings), because that stage reads recover. Every other model's stage reads data alone, so no record explains its halt. A record counts as journaled from the decision on where it comes after the last entry the replay's journal copy holds, which the journal's order decides rather than the time the entry carries.

**Table:** What each record of shadow's explains

| Record standing at the decision | The differences it explains |
| --- | --- |
| A halt shadow's send stage stored, where the replay's send stage halted too | A verdict one side never gave, where the replay did not stop. The send stage journals its plan before either halt and asks the gate after, so the halt can leave an order unjudged and changes no order and no other verdict |
| A `hold` no clear names, a kill switch pull that the journal's fold of the switch holds standing, a loss stop fired and not cleared, or a strategy the run runs switched off from the decision on | A difference where shadow stopped. The loss stop explains none in the orders or verdicts of a close after a broker's trade, which goes out past a fired stop. So a close pages where it was held because the stop could not be read, because the store refused a firing's writes, or because a halt of its strategy, other than the retiring check's at its limit, or an old match record stood. So does one that a switch-on between the decision's time and its close ended |
| A strategy switched off before the decision and not back on | A difference where shadow stopped in that strategy's orders or verdicts alone, other than those of a close after a broker's trade, which goes out only while its strategy is off |
| A takeover, a broker's own trade or order the journal keeps unmatched, or an `outside_fill` that brings one in, journaled from the decision on | A difference in the orders or the verdicts where the replay did not stop, and a halt shadow stored alone |
| An order of the decision that shadow planned and never sent, abandoned for a quote's age | A difference where shadow stopped in that order alone, since shadow's gate read the wall clock after the decision's time and the replay's reads that time |
| A halt of shadow's send stage for a quote's age | That halt, on shadow alone |

`journal/switch.py`'s fold says which kill switch pulls stand, and the tool's clear reads the same fold. A pull's entry is journaled after its write, so a pull can reach the journal after the clear that ended it, and each rule compares the stored times of the versions the entries name rather than entry numbers. Four rules decide it.

1. A named pull stands under its name, and a pull from before named entries stands under `unnamed`.
2. A named pull whose own write created the blob ends every pull stored before it.
3. A clear by name ends each pull under that name stored before the version it read, and no other name's.
4. A clear from before named entries deleted the blob, so it ends each pull stored before the version it read, under every name.

A stored time counts whole seconds, so the store's order of two versions in one second is unknown. In the second of the version a clear read, the clear surely ends only the pull it can name: a clear from before named entries the pull whose version it read, and a clear by name a pull of its name whose version or random value it names. In the second of a creating pull's version, only that pull is sure to stand. Any other pull stored in such a second is in doubt, and each of three reads settles a doubt toward the error that costs it less.

1. The tool's clear reads a pull in doubt as standing, and refuses where its name is not `unnamed`. Read as ended while it stands, the pull would let the clear delete the switch under a cause that still stands. Read as standing, it keeps the switch pulled until a clear of a later second ends it.
2. The replay reads a pull in doubt as ended. Read as standing while it is gone, the pull would explain every difference where shadow stopped, so nothing would page until a clear of a later second. Read as ended, the difference pages.
3. On paper, the check for an order sent past a pull reads a pull in doubt as standing. Read as ended while it stands, the pull would hide such an order. Read as standing, the order pages.

A clear journaled whose write never landed ends its pull here while the blob still holds it, so the replay finds a difference it cannot explain and pages, which errs toward a page.

A halt on the replay alone never reads as explained, and neither does a stage that halted on both sides for different reasons, except the replay's send halt on a broker call shadow never made, which [Where shadow's send stage stopped before the broker answered it](#where-shadows-send-stage-stopped-before-the-broker-answered-it) sets aside. Shadow's records hold one cause of a halt on the replay alone: a stop or a hold cleared between the decision's time and shadow's send, which the replay's journal copy does not hold. That reads as `differs` too. A halt shadow stored for a clock fault, or for an order it sent late, also reads as `differs` unless a record that stops shadow explains it, because the replay runs on the decision's own time and cannot meet either. The comparison reads no drill's own record, the file that `ithildin drill record` writes to the account's bucket, outside the journal. A record that a drill leaves in the journal, such as a hold, a switch pull, a strategy switched off or a loss stop fired, explains a difference as any such record does. The comparison writes its result once a session, right after the send stage of the session's last decision, at close−20, while a drill's own record is written after the drill. So even if the comparison read it, a drill that acts on that last decision would write its own record too late. A session that a drill halted is compared as any session is, and a difference in it that nothing explains holds its digest, as [The rules that keep the environments apart](07-deployment.md#the-rules-that-keep-the-environments-apart) says.

A difference nothing explains is `differs`. That session holds its digest from paper for as long as shadow keeps it, until the owner's next merge builds a new one, as [The rules that keep the environments apart](07-deployment.md#the-rules-that-keep-the-environments-apart) says. It pages once per session. Most often the difference is one in code between the run and its replay, which a later digest fixes. Where the reason names a clock fault, a late send or a clear made just after the decision, or says shadow's send stage stored no answer from the broker, the cause is that event rather than the code.

A decision is `not compared` where the replay cannot run it: a broker call with no stored answer that the next section does not set aside, a caps blob rewritten since, a release blob that cannot be read, a folder past its size or at fault, or a stage the send stage reads that the replay has no handler for. So is one whose result or journal cannot be read. A decision not compared never reads as a match.

#### Where shadow's send stage stopped before the broker answered it

A send stage can halt before its broker answers anything. The replay then reaches a broker call shadow never made, finds no stored answer, and halts on that call instead. Without a rule for it, the decision could never be compared, and a standing pull or a takeover could never explain it. So the comparison reads such a halt as shadow's own stop at the send stage. Three things must all hold.

1. Shadow's send stage stored a halt, and no input of it did. An input's halt already reads as `matched`.
2. Shadow holds no answer from the broker to its send stage at the decision: no `read` entry of the send stage, and its result lists no `broker-read-<n>.json`, no lookup and no read of the broker's clock. A call that failed, or a breaker's probe, stores no answer, so it passes this test too.
3. Every broker call the replay could not answer is its send stage's. A call recover could not answer still leaves the decision not compared.

Every send halt shadow stored before its send stage stored any answer from the broker, where none of the send stage's inputs halted, meets all three, where the replay goes on to call the broker. A send stage that stored an answer and then failed to journal its `read` entry stays `not compared`. These are the usual causes.

- A takeover of a claim whose runner is gone, which halts at the claim, before the sync.
- A clock fault, which halts before the claim and the sync.
- A breaker's refusal, which the send stage meets once its claim is its own. The replay builds no breakers, so it never refuses. Where the account's caps hold it on the broker's breaker, the refusal first journals a hold, which explains the refusal while the hold stands.
- A sync whose broker read failed, or that the request budget held back before it was sent.
- A store fault before the sync, or a broker that could not be built.

The replay still runs every stage, and each stage's halt other than the send stage's is compared as usual, so a halt on the replay alone in recover, risk or portfolio construction still reads as `differs`. The replay's own send halt, on the call it could not answer, is set aside. Shadow's send halt becomes a difference on shadow's side at the send stage, and its reason says shadow's send stage stored no answer from the broker at that decision. Only a record that stops shadow explains it: a hold, a standing pull, a loss stop fired, a strategy switched off from the decision on, or a takeover or a broker's own record journaled from the decision on. With none standing, the decision reads as `differs`, so a send stage that dies at its claim every session still fails shadow. The long wait's page tells a person to clear its pull once the send of each decision already due has ended. Paper and live need that quick clear, and on shadow a pull cleared before the earlier of the next decision and the close explains nothing, so a real takeover then reads as `differs` and holds the digest. At the session's last decision that limit is the close, and a clear after the comparison's one read of the journal goes unseen.

#### How paper's decisions are judged

Paper's comparison, in `monitoring/paper.py`, asks one question of each decision: did paper send the orders the strategies give? It matches orders by `client_order_id`, so a strategy held back on one side moves no other strategy's order. A decision's orders are those of its `decision` entry and of each `close` entry it journaled. A contract suite's orders belong to no decision, so they are left out. A contract suite is the set of test orders that checks a broker's adapter.

1. **An order paper sent** has a `sending` entry in the journal, and no `abandoned` entry by the end of the decision's send stage. A gate's pass is not enough, because an order can pass the gate and never leave.
2. **An order the replay emitted** is one the replay planned and its gate passed.
3. **The end of the send stage** is the time the store gives the stage's result, plus two seconds. The store gives a time in whole seconds, so one second covers what it cuts off. The other is `CLOCK_BOUND`, by which the VM's clock may differ from the store's.
4. **An order under a time the plan does not list** is judged at the session's last decision, where that time or its `sending` entry is of that day, since no other decision would judge it. An order is judged by none where no comparison of its time's day, or of its `sending` entry's day, runs after that entry. One sent after its own decision's send stage ended is no error where the replay gives it too and no stop it should have obeyed stood before its `sending` entry.

**Table:** How each paper decision ends

| What the two sides show | How the decision ends |
| --- | --- |
| Paper sent every order the replay emitted, and no other | `matched` |
| A stage before the send stage halted, and paper sent nothing | `matched`, with no replay. The journal is read first, so an order sent past the halt is still found |
| Paper sent an order the replay did not emit | `differs`, whatever record stands |
| Paper sent an order while a hold or a kill switch pull stood, or, for any order but one of a close after a broker's trade, while a fired loss stop or its strategy's switch-off stood | `differs`. The replay can repeat this fault and match, so the journal shows it |
| Both hold an order, and its instrument, quantity, type or time in force differs | `differs`, whatever record stands |
| The replay emitted an order paper did not send, and a record explains it | `explained` |
| The replay emitted an order paper did not send, and no record explains it | `differs` |
| A stage halted on the replay alone | `differs` |
| A stage halted on paper alone, or in other words than on the replay, and no order differs | `explained`, with the halt named. A broker's fault can halt a send, and the halt pages by itself |
| An input, the journal or the time of the send stage's result cannot be read | `not compared` |
| The run's worker names no account or no folder for the replay | `not compared` |

Beside an input that is missing, these four things leave a decision `not compared`, as they do on shadow.

1. The caps blob was rewritten after the decision.
2. The replay asked the broker something paper's run stored no answer to.
3. An order's read of the broker's clock failed or was not stored.
4. An order was given up after its `sending` entry and before that read, because another check stopped it.

The replay reads no blob of a hold or a pull, and of the switch-offs it reads only those the `decision` entry or a `close` entry names. So it can send an order one of those should have stopped, just as a faulty send would. It reads a loss stop from its journal copy, so it misses one fired after the decision's time. The order path reads each of them before it journals an order as `sending`, and again after. So the comparison reads the journal: an order whose `sending` entry comes after a standing entry of one of those is a found error. A close after a broker's trade goes out while its strategy is off, and past a fired loss stop, as [Which orders a stop refuses](#which-orders-a-stop-refuses) says, so neither counts against a close.

A decision that `differs` is a found error. A bug that halts paper before its send stage reads as a match here, since neither side holds an order. That halt pages by itself, and `replay.json` counts the decisions replayed, so a reader can tell a session that matched from one that never traded.

#### Which records explain an order paper did not send

A record explains a missing order only where it stood when paper's send stage ended. A later record does not count, and a later clear does not erase one.

**Table:** Each kind of record, and the missing orders it explains on paper

| Record | Orders it explains |
| --- | --- |
| A `hold` or a kill switch pull, standing | Every order of the decision |
| A fired loss stop, standing | Every order of the decision, other than those of a close after a broker's trade, which goes out past it |
| A `strategy_off`, standing | That strategy's orders, other than those of a close after a broker's trade, which goes out only while its strategy is off |
| A `takeover`, an order, fill or record of the broker's that the journal keeps unmatched, or an `outside_fill`, journaled from the decision on | Every order of the decision |
| An `abandoned` for the order | That order, unless paper's gate refused it |
| A halt paper's send stage stored at the decision | Every order of the decision, other than one paper's gate refused. Where the replay's send stage halted in the same words, none of a close after a broker's trade |

The last two rows leave out a refused order because a refusal leaves both records itself: an `abandoned` for the refused order's partners, and the stage's halt. Without the exception, a gate that wrongly refuses on paper would explain itself. A gate handed a loss stop is right to refuse, even where the journal holds no standing one. The store may not have let anybody read the stop, or a clear may be journaled whose delete the store refused. So the halt explains that order. A close after a broker's trade goes out past a stop that fired, so there only a stop the gate could not read makes the refusal right. A fired stop also halts the send stage on both sides, but only after that close has gone, so a halt in the same words on both, an entry's number aside, is no reason to miss one.

What ends a record is judged by what the ending entry names. A `clear` ends the hold it names, even where recover journaled that hold late. A `strategy_on` ends the switch-off it names and each one stored before it, because a second switch-off writes over the first. Where two pulls and a clear share one stored second, nobody can say whether the second pull still stood. It then explains no missing order, and an order sent past it is a found error, so either way it pages. The price is a false page in one rare case. Where both pulls carry one name, the clear ends both, yet each order after it reads as sent past a pull until a pull and a clear in a later second.

The price of the last row is that a bug which halts only paper's send stage reads as explained. That halt pages by itself. The row covers a send stage that takes over from a lost runner, which halts and can leave no `takeover` entry.

A loss stop cleared between a decision's time and its send makes a false found error. The replay starts from the journal as it stood at the decision's time, so its send stage halts on that stop before it plans, while paper sends its orders. The decision's `why` then says that send stage halted with "loss stop stands" on the replay alone, and `ithildin status` names the clear and its time. Such a decision shows nothing about the code, so the next session's comparison is the one that judges it.

A close after a broker's trade that paper never planned makes a false found error too, because no entry of the journal says why it was not planned. The replay starts from the journal as it stood at the decision's time and reads no halt of a strategy, so it emits the close. Two kinds of thing do this.

1. **A halt of the strategy, other than the retiring check's at its limit, or an old match record that stands as its close would be planned.** The page that a leg of the close stays open names it.
2. **A switch-off or a switch-on of the strategy between the decision's time and that plan.** Either ends the close, and no page goes out. `ithildin status` says a later switch-off ended it, and the journal holds each switch.

Where either comes after the close is planned, each leg not yet sent ends `abandoned`, which explains it.

#### What paper's comparison pages

Five pages go out, each once a session.

1. **The found error.** Its reason names the session, the count of decisions that differ, the first one's time, the strategies, the command that switches one off, and where to read the result. It names each strategy with an order that differs, or every strategy the decision ran where only a halt differs.
2. **A decision that could not be compared.** Its reason names the session, the count and the first input that could not be read. The session never reads as a match.
3. **The comparison's own halt.**
4. **A slow comparison.**
5. **A replay's folder near its limit.**

None names an order, a quantity or a position, in the page or in its reason. `replay.json` holds that detail in paper's own bucket. [When a comparison with a replay pages on paper](../what-a-person-runs.md#when-a-comparison-with-a-replay-pages-on-paper) gives the steps for the first two, and for a session with no result. The other three have rows in [Every alarm and its drill](../halts-and-drills.md#every-alarm-and-its-drill).

A page the push channel refuses is tried again only while its own run lasts. The comparison runs at the end of the run, so a found error's page can be lost that way. [#277](https://github.com/l3a0/ithildin-runtime/issues/277) will carry such a page into the next run.

### What a missing comparison pages

A comparison that never ran pages nothing itself, so monitoring checks for its result from outside, on shadow and on paper, at each decision and each ping-only entry, in `monitoring/jobs.py`.

1. **Which sessions it checks.** It walks back day by day to the newest earlier run in which monitoring stored a result with no halt or a ping-only record, that run included. A halt there proves nothing, because the supervisor writes one as the result of every stage a halted run left without one. So the next run in which monitoring works checks each session, and a session skipped between two compared ones still pages. The walk goes back 31 days at most. It also stops once the store has not answered for three plans, and the next entry walks again. A plan the store leaves unanswered for a whole run pages as unread. The next run walks no further back than that run, so the plan's session never pages as missing. A plan that was read and holds no plan pages and stops nothing.
2. **What owes a result.** Each run whose `plan.json` holds a decision owes one. A session with every strategy off stores a result that matches with no orders, so it raises nothing. A day with no plan held no run.
3. **What reads as missing.** A result that is absent, empty, halted or unreadable, or whose file is gone or holds other bytes.
4. **How it pages.** Once in a run for each session that owes a result, and once for each plan that cannot be read, which never reads as no session. Neither halts monitoring's stage.
5. **When a session can page twice.** A run walks past a later run whose plan or whose monitoring's record it could not read, and past one in which monitoring stored a halt at every decision. So it can page a session an earlier run already paged.

The first session after a release that turns the comparison on for paper pages once, because the older release stored an empty result for the session before it.

### A new release over an open sample, on paper

A registered sample judges one strategy, and paper takes new releases while the sample runs. A release that changes one of that strategy's orders changes what the sample measures, so design.md's [A strategy is judged over a sample, and runs unchanged through it](../design.md#a-strategy-is-judged-over-a-sample-and-runs-unchanged-through-it) asks each release for a replay of the sample's sessions. That replay runs overnight on paper's VM, as soon as paper takes the release, in `monitoring/release_replay.py`, with the replayer of [How a decision is replayed](#how-a-decision-is-replayed). It holds back no promotion, no rollback and no session.

The figure below is a C4 dynamic diagram of one night.

```mermaid
sequenceDiagram
    autonumber
    participant R as The promotion job
    participant G as Paper's VM group
    participant T as The host's timer
    participant P as The host's provisioning step
    participant J as The replay's container
    participant B as Paper's bucket
    participant O as The owner's phone
    participant V as The supervisor, next session
    R->>B: writes paper's pin with the new release
    R->>G: asks for a VM where none is up
    T->>P: starts a try every 15 minutes from 18:00 to 07:00
    P->>B: reads which release paper's pin names
    P->>P: checks and pulls that release's image
    P->>J: starts it as monitoring's own user
    J->>B: reads the journal, for the sample and its decisions
    loop each session of the sample that ran on another release
        J->>B: reads the session's inputs and the orders its own release gave
        J->>J: runs the session again under the new release
        J->>B: stores how each decision compared
    end
    alt an order differs
        J->>B: stores that this release differs
        J->>O: pages the release and the first session that differs
        V->>B: lists the releases that differ
        V->>V: ends the sample if it ran a decision on one of them
    else every order is the same
        J->>B: stores that this release settles what is owed
    end
    T->>P: starts the next try
    P->>P: finds the night's work done and ends the VM
```

#### What each release is compared with

Each session is compared with the orders its own release gave. The comparison in the session, `monitoring/replay`, already replays each decision under the release that ran it. On paper it stores the orders that replay emitted, and each halt a stage of it stored, in `emitted.json`, beside `replay.json`. The night's job runs the session again under the newer release and compares the sample's strategy's orders alone.

The orders paper sent would be a weaker measure, because a hold, a halt or a switch-off can stop an order, and a change to an order that was never sent would then pass. The release just replaced will not do either, because paper can take two releases between two sessions, and the first of them never ran a decision.

Two things a replay reads would otherwise be tonight's rather than the session's, so the replay takes each from the session's own record.

1. **The caps.** The owner may have rewritten the caps blob since, so `emitted.json` holds the bytes the session's comparison read.
2. **The hash each stored file names its strategy's configuration by.** It covers the strategy file's bytes, a comment included, and a stage halts on a file whose hash is not its own. So the replay's stages carry the session's hashes. A changed setting still ends the sample, through the supervisor's own check of [the decision path](#what-ends-a-sample).

Each decision's orders are compared in the order they were planned, by instrument, quantity, type and time in force. Their ids are left out, because an id numbers an order across every strategy's orders, so another strategy's change would move it.

#### What is owed, and what settles it

What is owed is read from paper's pin and from the plans its sessions stored, never from the promotion's records, because a promotion's record can name a release paper never ran.

**Table:** What one release's replay of a sample ends as, once every session has a result

| What the night found | What it stores | What follows |
| --- | --- | --- |
| An order of the strategy differs, is missing or is new | The session's result, and a record that this release differs | It stops at that session and pages. The next section says when the sample ends |
| A decision could not be read, or has no recorded orders | The session's result, with why | The replay stays owed, and it pages once for each set of such decisions and reasons. It never reads as equal. A stage that halts under this release and not in the session's own replay counts here, or one that halts in other words, because a file of an older format halts a stage as a changed rule does. The next night runs again a session that could not be read |
| Every decision read, and no order compared | Each session's result | No evidence, so the replay stays owed |
| Every order equal | A record that this release settles the sample through its last session | Nothing is owed for any release before it |

1. **One release settles every earlier one.** The debt ends once one release gives the recorded orders of every session, since that release then explains the whole sample. A session that ran on it counts as it stands. So no old image runs again.
2. **A sample with no decision owes nothing,** because no session exists that a release could have changed.
3. **An ended sample still owes its replay** where its end can give a verdict, which is an end by its size, its most trades or its longest span. Its later sessions are not the sample's, and none is replayed.
4. **With no such sample the job reads the journal, writes that it had nothing to do, and pages nobody.**

#### When a difference ends the sample

Paper has traded on a release once the sample has run a decision on it, whether or not that decision sent an order.

1. **Before then**, the owner can roll paper back, and the sample goes on. The page names the release to go back to, and says so where that release's own replay has not settled the sample yet, since it can still differ. [When a release changes an order of an open sample](../what-a-person-runs.md#when-a-release-changes-an-order-of-an-open-sample) gives the steps.
2. **After it**, the supervisor ends the sample under the cause `release_changed_orders`. Its [retiring check](#the-retiring-check) lists the stored records of releases that differ, and ends the sample where a plan of a day the strategy decided on names one. That is at the next session's start where paper had already traded on the release, and just after the release's first decision where it had not. The job itself writes no journal entry.

A difference found after paper traded on the release ends the sample too, since the rule looks at every release the sample has run.

#### How a night runs

1. **The timer.** `ithildin-release-replay.timer` starts a try every 15 minutes from 18:00 to 07:00 New York time, every night of the week, on a VM that is up. The day's VM stays up for the evening's first tries, and a release that arrives later starts a new one, as [How paper's VM starts and ends at night](07-deployment.md#how-papers-vm-starts-and-ends-at-night) says. The run's stop is over by 18:00. A try still running when the next is due is left alone.
2. **The host's step.** `ithildin_provision.py release-replay` reads the release's pin and the strategies' pin from the bucket. A [strategy bundle](../design.md#where-a-strategy-comes-from) can change an order as an image can, so the job counts an image with another bundle as another release, in every record, key and page. Where the night's work under that release is done it starts no container and ends the VM. Otherwise it checks the release's record and its attestation and pulls its image, as the morning's pin step does. It writes the digest to a file of its own, `/run/ithildin/release-replay/pin`, and leaves alone the pin file a run starts on.
3. **The container.** It runs as monitoring's own user, with monitoring's settings and credentials and a state folder of its own.
4. **One try.** A read the store does not answer ends it, and the next one reads again. Otherwise it replays for at most 45 minutes, `RELEASE_REPLAY_SLICE`, and no later than 07:45. Where one decision never returns, the program ends itself 5 minutes later, `RELEASE_REPLAY_GRACE`. Each session's result is stored as it ends, so the next try starts at the first session with none. A release promoted meanwhile waits for one try at most.
5. **The morning.** The job reads nothing once a session has started. A try stops between two decisions at 07:45, and the program ends itself by 07:50 where one never returns, whenever the try started. The host ends a program that could not end itself, such as one whose container never starts, 51 minutes after it began it. The group's own timer ends the VM at 08:00, and the run starts on a new one.
6. **A night that never ran.** A timer that is off, or that no apply brought to the VM, fails nothing by itself. So the supervisor looks once a run, on paper: where an earlier session of an open sample ran on another release than the day's, and no replay under the day's release has stored anything, it pages. It halts nothing.

#### How long it may take

One release's replay of one sample may take 12 hours, `LIMIT`, summed over the sessions it finished on every night. A session the job never finishes adds nothing, so it shows as the unit's failure or as a night that ends with the replay still owed. It pages at 9 hours, and again at the limit, where it stops. That release's replay then stays owed until a later release's settles it.

A sample of 505 sessions is the size to design for. Paper's comparison in the session of 2026-12-28 took 52 seconds for 18 decisions, as [the proof on #908](https://github.com/l3a0/ithildin-runtime/issues/908#issuecomment-8164440642) records, and at that rate 505 sessions take about 7.3 hours. A night of 12 or 13 hours holds that, and a release that arrives after midnight may need a second night. After a Friday night that is Monday's, as [How paper's VM starts and ends at night](07-deployment.md#how-papers-vm-starts-and-ends-at-night) says. Nobody has measured the job itself on the VM, which [#957](https://github.com/l3a0/ithildin-runtime/issues/957) does.

#### How the job pages at night

The forwarder, which sends every other component's alarm lines, stops at 17:30. So the job uses two routes that need no forwarder.

1. **Monitoring's own push** carries what the job finds: a difference, a decision it could not read, and the time limit. The page is claimed under the sample's first run, so it goes out once. A page with no record that it went fails the try, and a later one pushes it again. Once a sample has ended with no verdict due, nothing pushes an earlier page of it again, because the rollback it offers no longer helps, and the supervisor's own page has said that the sample ended.
2. **The unit's failure handler on the host** carries a crash, a refused release, a try that ended itself, and the failure that follows a page that did not go. A refused release's page quotes why. It pages once an hour while the failure repeats.

[Drill paper's overnight replay](../what-a-person-runs.md#drill-papers-overnight-replay) gives the drill.

#### What the job costs, and what it cannot see

The job adds no role, credential or store. Monitoring's role already reads everything it needs and writes its own part of a run. Having the VM up for it takes three permissions on roles that exist, which [How paper's VM starts and ends at night](07-deployment.md#how-papers-vm-starts-and-ends-at-night) names. The price has ten parts.

1. Paper's VM holds one more timer, one more unit and one more command root runs, and they reach it only through a VM apply.
2. A release that adds a call to the broker, or that reads a field an older session's files lack, cannot replay the sessions before it. They stay owed, and the page says so once.
3. A decision where a stage halted before the send stage gave no orders. It is counted apart, so a release that would no longer halt there is not seen. Neither is a change that shows only in a fill, a report or the retiring check, whose pull request has to say how its effect was judged.
4. A release whose stress record is withdrawn, or replaced by a larger one, can give another order on a session's own caps. That reads as a difference, since the release would have sent another order.
5. Each decision copies the journal into the replay's folder, so a longer journal makes every session slower, and past the folder's 64 MiB none can be replayed. The comparison in the session meets that limit first and pages at three quarters of it.
6. A release that no longer ships the strategy, or a pin back to a release from before this job, replays nothing. The first leaves the sessions unread. The second fails each try and pages once an hour.
7. The missing-night check shows only a release with nothing stored. A job that stops partway through a sample leaves its verdict waiting, and no page of its own says so.
8. A release that rewords a halt of the send stage leaves unread each older decision that halted in the old words, although nothing it does changed. The page's reason holds the new words, and the owner decides whether the sample's verdict can do without those decisions.
9. An ended sample whose orders a later release changed on purpose never settles, so each release after it replays up to the first difference and pages once. [#919](https://github.com/l3a0/ithildin-runtime/issues/919), the verdict, has to say what such a sample gives.
10. A decided session whose plan is lost, or that this release cannot read, fails every try, because nothing else says which release ran it. The sample can then never settle, and the host pages each hour of the night. The supervisor pages too, unless a result under the day's release is stored.

### The outcome match and the retiring check

A request lost without a record changes a strategy's sample with nobody deciding to. So the supervisor checks that each strategy's target at each decision ended in a recorded outcome, as design.md's [A strategy is judged over a sample, and runs unchanged through it](../design.md#a-strategy-is-judged-over-a-sample-and-runs-unchanged-through-it) asks, in `runtime/supervisor/match.py`.

#### What the match compares

Portfolio's `target` file of each decision is the left side, because execution cannot write it. The right side is the `decision` entry execution journaled, with the orders it planned.

**Table:** What a strategy's request needs, and when it is unmatched

| What it needs | Unmatched when |
| --- | --- |
| The entry names portfolio's file | Its `inputs["targets"]` is absent, names another key or other bytes than those stored, or the file is not stored. Every strategy the deployment runs, and each the entry names, is then unmatched, since the entry is execution's and cannot vouch for what it left out |
| The entry copies portfolio's target | The strategy's copy differs from the file, or the file holds no target of it |
| Each order it planned ends | An order has no intent journaled, or has not ended once its request leaves flight |
| Each order traces to a target | An order's strategy has no target in the file |

A strategy whose target the entry copies and that planned no order, such as a change that rounds to zero shares, is matched by the entry itself. An order another entry plans, such as a close after a broker's trade, belongs to the check of orders back to their causes, which each reading of the journal makes: it halts on an order its entry does not plan. A second end entry for one order never reaches the match, because the journal's fold refuses it and every reader's view halts.

#### When a request leaves flight

A request is in flight until a written time, counted as each item below says, in `runtime/supervisor/deadline.py`.

1. A market-on-close order's request, until thirty minutes after its session's close, `IN_FLIGHT_AFTER_CLOSE`. The read after the close waits five minutes, so its fills have posted by then.
2. A day order's request, for `DAY_ORDER_WINDOW`, five minutes, counted from the later of two times. One is the decision's last acknowledgement, the newest `acked_at` of any order the decision planned. The other is when the store stored the decision's send result, which the match reads with `head`. While that result is not stored, a decision with an acknowledged order stays in flight, unless every day order of it has ended. The supervisor's stall an hour past the close stores none, and its reason names the missing result. The window counts from the decision's last acknowledgement rather than each order's own, because the match judges nothing while any order of the decision is pending. Counted from each order's own, an order acknowledged at once would run out its window while a second order's lookup ran. A market order fills in seconds, and the window has to cover one pass of the read that journals its fill, which the sync thread runs about once a minute, as [What the sync thread does between decisions](#what-the-sync-thread-does-between-decisions) says. A decision with none of its orders acknowledged keeps its decision plus `IN_DOUBT_LIMIT`, five minutes, for each day order. The price is one `head` read on each supervisor tick while a day order's decision is in flight, and that a send result not stored, at a decision with an acknowledged order, holds back judging every later decision of the account until one is stored or every day order of the decision has ended.
3. A market-on-close order the broker acknowledged and still holds working, `Acknowledged` or `PartlyFilled`, until thirty minutes after the next session's close. This holds in every mode. The simulated broker fills an order on the close only at the first call after the close that reads the close's price. On shadow no snapshot holds the close until marketlake's 18:30 sweep stores it, so every order on the close is still working at the read after the close. The evening step after the sweep reads the close and fills the order the same evening, as [After the sweep, on shadow](#after-the-sweep-on-shadow) says. Where the close is still missing at that step's last try, the next decision's recover fills it, as it would in a backtest. The match walks decisions oldest first and stops at a request in flight, so until then it judges no later decision of the account. A broker that fills or expires its orders at the close has ended them by the read after the close, so on paper and live this time matters only for an order the broker left working, which recover's alarm on an order open past its close pages at the next decision. The price of holding the order in flight is that this page comes about 23 hours after the match would have paged, and about three days after across a weekend or a holiday, since a Friday order's next session is Monday's. The price also covers the rest of the account: while the order waits, a dropped outcome of any later decision of the account, on any strategy, pages no earlier than the order leaves flight, and nothing else pages it before then.

A request exactly at its time counts as unmatched. A decision whose orders have all ended is judged at once. An order in doubt, or one with a cancel sent and not settled, stays pending under the supervisor's own deadline for it, and holds its request in flight.

#### One run of the match

The supervisor runs the match at its start, before it writes the release file that starts any worker, and again on each tick. One run takes five steps.

1. It reads the journal and walks each `decision` entry past the position it last recorded, oldest first. A request still in flight stops the walk there.
2. For each strategy with no outcome, it writes the strategy's halt with the cause `outcome_match`, at the decision's time. Execution's controls then refuse that strategy's new orders, and each strategy no mismatch halts trades on.
3. It pages each strategy under a cause of its own, so the forwarder holds none as a repeat of another, naming the strategy, the decision and why. It names no position, quantity or order, because a page leaves the platform for a third-party channel, so its reason counts the orders a request planned, while the halt's reason names each. It tells a person to compare the strategy's positions and working orders at the broker's site with what `ithildin halt explain` lists on the laptop, and to cancel there before today's cancel cutoff each working order of it that adds to a position, until [#306](https://github.com/l3a0/ithildin-runtime/issues/306) cancels them. A page sent at or after the cutoff says it passed and tells a person to confirm at the broker's site that no working order of the strategy rests into the next session, and to cancel any that does, other than an order of a close after a broker's own trade. On shadow it says instead that no step waits at a broker, and gives no time.
4. It moves its position past every entry it judged, matched or not. So each request is judged once, and a halt a person cleared is not raised again for the same request.
5. It stores a `MatchRecord` naming the position, how many targets it judged and what [the retiring check](#the-retiring-check) found, at `runs/<deployment>/<run>/match/<UTC time>.json`. It stores one each time the position or what the retiring check found changes, and at least every five minutes, `MATCH_EVERY`.

A run that crashes between a halt and its record judges the request again from the last record. The halt's key is set by the decision's time and still holds an unreleased firing, so no second firing is raised, and only the page repeats. The first start of the release that builds the match finds no record in the fourteen days before it, `MATCH_LOOK_BACK`, so it starts at the journal's head and judges nothing older.

#### The retiring check

A strategy that is losing for good has to stop on a rule set in advance, from its sample's first session on. A **registered sample** is a paper run whose size, measures and limits one tracked file, its registration, fixed before it opened, as design.md's [A strategy is judged over a sample, and runs unchanged through it](../design.md#a-strategy-is-judged-over-a-sample-and-runs-unchanged-through-it) says. The retiring check, in `runtime/supervisor/retiring.py`, runs in the same pass as the match, for the newest sample each strategy opened. Where a newer sample is opened before its first session, the check goes on judging the earlier one through the day before that session. It goes on past a sample's end while this release runs the strategy, or while the strategy holds a position or has an order out. An account that never opened a sample records that nothing was measured and trades on.

##### What the retiring check compares

It compares one fall with one limit. The fall is how far the strategy's net result stands below its highest point since the sample opened. The limit is the fall the registration names, and a fall at the limit reaches it. A sample that made 300 dollars and now stands at 180 has fallen 120.

The net result comes from [the one function that works out a strategy's daily result](05-building-blocks.md#a-strategys-daily-result-comes-from-one-function), over every position since the opening, with three choices of the check's own.

1. An open position is marked at the session's last decision, and is charged what closing it would cost.
2. A session whose mark was refused is marked at its official close instead, once a later session's stored bars hold that close. So one refused quote leaves one session not measured, rather than every session after it.
3. A record the broker booked on its own, such as interest or a dividend, is left out of the fall. Each `MatchRecord` lists the amounts by kind.

A mark taken at the last decision is not a mark at the close, which is what the registered measure uses. A fill in the closing auction also comes after that mark, so the fall holds the move between the two. The price is that this fall and one measured close to close can differ within a session, so a registration's limit has to allow for that difference. [#917](https://github.com/l3a0/ithildin-runtime/issues/917) sets the first one, from figures worked out for the strategy it registers, as [the retiring limit](../research-log.md#the-retiring-limit) of the research log did for `chan_bollinger`, which is retired.

Each judging works out every session of the sample at the cost terms of the release that runs it, so a release with new costs moves past falls too.

##### When a session is judged

Each session is judged once, after its read after the close has stored a result, so that day's fills are in. The run's stop waits for it. A session nobody judged, such as one whose supervisor died, is judged at the next start, before any worker is released, unless [an entry has to wait](#in-what-order-the-check-writes). Several such sessions are judged one at a time, oldest first, each on its own counts and its own fall and with no trade or fill of a later one, so the bound reached first is the one that ends the sample. What the journal shows ended it, such as a trade the broker made itself, counts from the session of its entry, which is the last one that had opened when the entry was made. The `MatchRecord` keeps the last session judged, so a halt a person cleared does not come back for that session.

**Table:** What judging a session leads to

| What the check finds | What it does |
| --- | --- |
| The fall is below the limit | Records the fall and the sample's counts |
| The fall reached the limit in any session of the sample | Halts the strategy as `retired`, ends the sample if it is still open, and pages the owner. A later session at the limit pages no more |
| An input is missing: a mark, the read after the close, a cost term, or a journal that holds an unmatched fill or one in dispute nobody has cleared | Records why the session was not measured and pages, and one such session alone halts nothing. The second such session in a row, `RETIRING_MISSES`, halts the strategy as `retiring_unmeasured` |
| The registration is missing, or is not the file the opening names | Halts the strategy as `registration_lost` at the start that finds it, once in each run while that lasts, and pages. An ended sample of a strategy this release no longer runs, with no position and no order out, halts nothing |

Where the supervisor was off for several sessions, each session it cannot measure counts toward the two. A row of such sessions holds one halt, however long it runs, and a session missed after a person cleared it raises another. Where it lost its own place too, such as after a rollback, they count as one and only the last is judged, because the check cannot tell how many it had already judged. The sample's cause can then be a later one's.

A session judged late is also judged with what has arrived since: a trade the broker made after its close, a later close for a mark that was refused, or a fill no order explains. So the fall, the cause, or whether the session could be measured, can differ from what its own evening would have found. A trade the broker made after the close at a better price can even bring a fall back below the limit, and then no `retired` halt comes. A fall still at the limit halts the strategy once a session can be measured, because each judging looks at every session of the sample.

A strategy this release no longer runs states no cost terms, so its fall is not measured while it still holds a position. Its sample has ended, it sends no order, and the check pages each session and holds it.

##### What ends a sample

The first of these ends the sample. A `sample_ended` entry in the journal records the cause.

**Table:** The cause each end of a sample is journaled under

| What happened | Cause |
| --- | --- |
| The strategy reached the registration's limit | `retired` |
| The sample reached its registered size, in closed trades or in sessions the strategy decided in | `registered_size` |
| Its closed trades reached their upper bound | `most_trades` |
| It ran its longest span in sessions, pauses included | `longest_span` |
| The release's version of the strategy's decision path is not the one the sample opened on, or the release no longer runs the strategy | `decision_path` |
| A release the sample ran a decision on gives another order than a recorded one, as [the overnight replay](#a-new-release-over-an-open-sample-on-paper) found | `release_changed_orders` |
| A hard cap of the strategy's stood above its value at the opening | `raised_limit` |
| The stress move stood below its value at the opening | `lowered_stress_move` |
| The broker traded the strategy itself, so the sample has no verdict | `broker_trade` |
| The owner declared the end in a file beside the registration | The cause that file gives |

The caps are read from the account's caps blob and from every verdict journaled since the opening. So a cap raised and lowered again between two reads still ends the sample. A cut, a limit returned to its opening value and a net cap that follows the account's value keep it open.

**Table:** Which sessions count toward the registered size

| What covered the session's decision | Does it count |
| --- | --- |
| Nothing | Yes |
| A person's switch-off, or a pull of the kill switch, whoever made it | Yes, so a pause a person starts cannot stretch the sample. It ends no sample and counts as no override |
| A halt of the whole account, or the loss stop | No, from the first decision after it was raised to the clear that released it |
| A halt of the strategy, or [an old record](#when-execution-refuses-orders-on-an-old-record) execution refused its orders on | No, unless a person had switched the strategy off as well |

Every session counts toward the longest span. A session whose fall could not be measured counts toward the size as well, so a sample can end on its size there, and a fall at the limit found later still halts the strategy. A trade the broker made itself ends the sample only once the owner has confirmed that the trade was the broker's own.

##### In what order the check writes

Each pass looks for ends in this order, and the first it finds is the sample's cause.

1. Each session still to judge, oldest first: what the journal shows of that session or an earlier one, then the fall, then the counts. The journal shows a verdict whose caps stood above the opening's, or a trade the broker made itself.
2. What the journal shows of a later session.
3. What stands now: a declared end, the decision path, the caps, and a release that changed the strategy's orders.

A pass that finds an order on its way to the broker writes no journal entry for that strategy's samples, and the next tick goes on from there. A session's `retired` halt takes no number in the journal, so it is written before any entry of that session, and another strategy's wait never holds it back. The halt for sessions that could not be measured comes after that entry, so it can wait with it. A session after one whose entry waits is judged on the pass that writes the entry, at most five minutes later. An order is on its way from its `intent` entry until its `sending` entry, and an entry written between the two would make execution give the order up. An `intent` more than five minutes old holds nothing back, because the process that wrote it has died.

A pass can die between any two writes, so the next pass has to finish the rest without doing anything twice.

1. The strategy's `retired` halt, whose key comes from the sample's opening. A second pass finds it already there.
2. The `sample_ended` entry, skipped where the journal already holds the end.
3. The sample's `ended.json`, which [the promotion job reads](08-crosscutting-concepts.md#the-two-records-of-a-sample).
4. The page.
5. The `MatchRecord`, whose `retiring` text says which sessions were judged and which ends have paged.

A pass that dies between the page and the record pages once more. One that dies before the record can also raise once more a halt that was cleared meanwhile. A person clears it again. The check itself clears a retired one again, and where the caps ask for the owner's release, the owner gives it again. Once a run, the check also compares the stored records with the journal, and pages where they name different open samples.

##### What releases a retired strategy

Only the first session of a newer registration's sample does. `ithildin halt clear` refuses the halt. A `clear` that a tool of an older release wrote does not last, because each pass before that session halts the strategy again, and sends no page for it. A pass reads the stored halts to know that a sample retired. The price is that the strategy can trade until the next pass that finishes, which is seconds later while the supervisor is well. Once the newer sample's first session has come, the supervisor journals a `clear` of the halt, naming the person who opened that sample. That holds even where the newer sample has ended by then, such as on a changed decision path, and the strategy then trades under the newer registration's own limit. On an account whose caps set `release_needs_blob`, as live's do, that `clear` alone releases nothing. There the owner runs `ithildin halt clear` after it, which then stores the owner's release, so switching the strategy back on stays the owner's.

##### What the check leaves undone

1. The rest of what [#919](https://github.com/l3a0/ithildin-runtime/issues/919) lists for a registration: the largest share of decisions scored by replay, the longest total pause and the most overrides. The check reads none of the three.
2. No halt cancels a working order, until [#306](https://github.com/l3a0/ithildin-runtime/issues/306) builds that.
3. A retired strategy keeps its position until a broker's own trade starts a close of it, which the check's halt does not hold, or a person closes it, which [#738](https://github.com/l3a0/ithildin-runtime/issues/738) builds. The check goes on measuring that position.
4. A release that adds a field to the hard caps cannot read the caps an older opening kept. The check then stops for the whole account, every strategy's included, and says so under [When the match cannot run](#when-the-match-cannot-run).

##### When execution refuses orders on an old record

The supervisor runs both checks, so a supervisor that died leaves nothing to stop a strategy that is losing. Execution therefore reads the newest `MatchRecord`'s time before the plan, before the gate and before the broker call, in `execution/matched.py`.

**Table:** What execution does with the newest record's age

| The newest record | Before the plan | Before the gate and the broker call |
| --- | --- | --- |
| At most twenty-five minutes old | Plans | Sends |
| Over twenty-five and at most thirty minutes old | Refuses each strategy's new orders | Sends |
| Over thirty minutes old, `MATCH_BOUND`, or none in the fourteen days before | Refuses each strategy's new orders | Refuses the order |
| Stamped more than a minute ahead of this machine's clock | Refuses each strategy's new orders | Refuses the order |
| One that cannot be read | Halts the decision | Halts the decision |

The table's first row and its last three hold for a close after a broker's trade too, and a refused leg of one is planned again at the next decision. Its second does not, because each leg of a close stands alone, so execution plans one on a record up to thirty minutes old. For the decision's own orders the plan asks for five minutes more, `PLAN_MARGIN`, because a pair's second order can go minutes after its first. Without them a record could go stale between the two and leave half a pair. A record stamped ahead says that one of two clocks is wrong, so its age is not known. The decision's stored result says why each order was refused.

Execution pages once for each record that goes stale. It stores no halt and cancels nothing, so orders go again as soon as the supervisor records a run, or, after a record stamped ahead, once this machine's clock passes that stamp. Until then a correct record of the same run does not replace the one stamped ahead, because the newest is the one stamped last. So a supervisor whose clock ran three hours fast stops orders for up to three hours after it is put right, and execution's page says so at the start. From that stamp the record stands for thirty minutes, even where the supervisor has died since. A limit on how many times a session that may happen waits, because it has never happened yet. The price is that a dead supervisor also refuses an order that would close a position. A backtest and a replay read no record, because no supervisor runs beside them.

#### When the match cannot run

1. The supervisor alarms once as the fault starts, and tries again on each tick. While the match cannot run, a request lost without a record halts nothing.
2. The run's stop waits for a match run at or after thirty minutes past the close. A match that has not run since then by an hour after the close stalls the run, so the next session's start holds every strategy. It also waits until the retiring check has judged the session of each strategy with a sample, under the same hour. A run that finished counts even where a request still in flight held its position, since the supervisor's own deadlines bound that request and the next process goes on from the record.
3. Monitoring reads the newest record's age at each decision and ping-only entry, in `monitoring/jobs.py`, and pages once a record is older than thirty minutes, `MATCH_BOUND`, or is missing or unreadable. It pages nothing for a record stamped ahead, which execution does.

The price of the stop's wait is a run that ends about twenty-five minutes later each session, while a lost request pages the same evening.

[When execution refuses orders on an old record](#when-execution-refuses-orders-on-an-old-record) says what an old record stops. A strategy that decides more often than its own time in flight fails its settings check under [#392](https://github.com/l3a0/ithildin-runtime/issues/392), not yet built, and no strategy today does.

#### Clearing a hold waits for the match

`ithildin halt clear` runs under a person's role and runs no match of its own, so the match keeps one writer. It refuses to clear the hold after a stop with no clean-shutdown record until the newest `MatchRecord` ran at or after the time the hold's blob says it was written, and has judged past every `decision` entry made by then and the hold's own `pause` entry, where one names it. So the clear waits while a request of the stopped run is still in flight, such as an order in doubt, a cancel not settled, an order on the close before thirty minutes after the close, or a day order whose decision has an acknowledged order and no stored send result, and while the match cannot run, whose own alarm names why. An order on the close the broker still holds working is in flight to the next session's close, and on shadow every one is until the evening step after marketlake's sweep fills it and runs the match, from 18:40 New York time. So on shadow a strategy held after an unclean stop can be cleared the same evening, once that match has stored its record. Where the close is still missing at the step's last try, at 21:40, the order stays working until the next decision's recover fills it, and the clear waits for that decision's send, as it did before the evening step.

### If an instance dies in the middle of a send

The journal entries carry the weight of hard limit 4, which says every order is journaled before it is sent. An order's `sending` entry is what makes a crash safe, because it tells the next instance that an order may have left.

The figure below is a C4 dynamic diagram.

```mermaid
sequenceDiagram
    participant X1 as Execution instance
    participant J as Journal
    participant X2 as Another instance
    participant B as Broker
    X1->>J: journals the sending entry
    Note over X1: dies before the broker answers
    X2->>J: reads an order in doubt, with no broker id mapped
    X2->>B: lists the broker's orders, starting from before that order's send
    B-->>X2: returns each order's broker id and client order id
    X2->>B: looks up by the broker's order id
    B-->>X2: returns what it holds for that id
    X2->>J: journals the answer, which maps the order
    Note over X2,B: Another instance asks, and never sends the order again
```

A client order id is an id the platform chooses and sends with the order. The broker gives the order an id of its own, and the journal maps one to the other on each ack. Every lookup goes by the broker's order id, because not every broker can find an order by a client order id.

An order in doubt has no ack, so the journal holds no broker id for it. `OrderPath` hands the adapter the order's intent through `find_order`. Beside the broker's raw bytes, the adapter's answer holds three things.

1. The broker's id, not found, or more than one.
2. Whether its list was whole.
3. Each paired row it read, converted at the adapter to the platform's `BrokerOrder`.

So `OrderPath` runs the match and the halts in one place. How the adapter finds the order is its own, so a new broker changes no line of `OrderPath`.

Three steps make every lookup go by the broker's id, Alpaca's included.

1. The adapter reads the broker's order list, open and closed orders alike, from the order's `sending` entry less a written overlap of 60 seconds, `OVERLAP` in `execution/order_path.py`. That is larger than twice the clock's bound of 1 second, since the broker dates an order by a clock of its own.
2. It returns the broker's order id from the row that carries the order's client order id.
3. `OrderPath` looks the order up by that id and journals the answer. Its ack maps the order like any other, apart from a late order under an older lease or an answer that disagrees with the `sending` entry, which halts first. A copy that shows the order rejected with nothing filled journals a `rejected` straight after the `ack`, built from the same answer. One that shows it rejected with a fill keeps it in doubt and halts, and so does one rejected beside a list row that shows a fill, or a state other than working, pending a cancel or rejected.

Each answer is stored as it came before anything judges it, at `lookup-<n>.json` under the prefix of the stage that looks it up with the first number left free, and a `read` entry names the file. That is recover's stage. Where execution's start in a later session looks up an order an earlier session left, as [A restart before the data is ready](#a-restart-before-the-data-is-ready) says, the file is `<start time>-lookup-<n>.json` under `execution/start`, named by the start's own time so two instances that start together store at keys of their own, unless their clocks read the same microsecond, which [#557](https://github.com/l3a0/ithildin-runtime/issues/557) covers. A lookup of the sync thread's pass is `<pass time>-lookup-<n>.json` under `execution/sync`, named by the pass's own time, so the replay counts none of them as a decision's own. The table below says what each answer comes to.

**Table:** What each answer about an order in doubt comes to

| The broker answers | What follows |
| --- | --- |
| The list fails | Nothing is stored or settled, and the decision halts naming the read |
| The list does not come whole | It is stored, nothing is settled, and the decision halts |
| A whole list, asked for once the order's time in force has run out, omits an order that nothing the broker said shows, neither in the journal nor in a stored read. A closing-auction order's time runs out at its session's close plus twice the clock's bound, and one for the day at midnight in New York at the end of its own session's day | A `lost` entry names the list's `read` entry, and the order is `Lost`, with an alarm that says whether it was sent is unproved |
| A whole list asked for before then omits the order | It stays `InDoubt`, and the decision halts, saying until when the order may still arrive |
| A whole list omits an order that the journal shows a list held before, by a `row_cancel` that names it or an `unmatched_order` whose row carries its client order id | It stays `InDoubt`, and the decision halts, because the broker had the order. The account stays halted while it is in doubt, and the owner rules on it |
| A whole list omits an order that a stored read of the broker since its `sending` shows, or that the broker's answer to its submit may show | It stays `InDoubt`, and the decision halts naming the stored read or the `in_doubt` entry, for the same reason |
| A whole list omits an order, and a stored read since its `sending` is missing, altered or cannot be read | It stays `InDoubt`, and the decision halts naming that file, because it may show the order |
| More than one row, or one row that differs in client order id, instrument, quantity, whose sign is the side, type or time in force, or a row under an id the journal refuses | Each row the journal can key is journaled as an `unmatched_order` and holds the account, and the decision halts |
| One row that matches, whose lookup by the broker's id fails or answers anything but that order | It stays `InDoubt`, and the decision halts. A copy that differs is journaled as an `unmatched_order`, which pulls the account's kill switch |
| One row that matches and shows the order working, pending a cancel or rejected, with nothing filled, and a lookup that matches and shows it rejected with nothing filled. The broker may reject it between the two calls | The `ack` and then a `rejected` are journaled, each with the lookup's bytes and the time its answer came, so the order is `Rejected` and leaves the book. The `rejected` says the broker rejected it after it had taken it, the words recover's sync writes for the same copy |
| One row that matches, and a lookup that matches and shows the order rejected with a fill | It stays `InDoubt`, and the decision halts naming the stored lookup and the filled quantity. The account stays halted while the broker answers so, and the owner rules on it, since no command settles such an order |
| One row that matches and shows a fill, or shows the order filled, cancelled, expired or in a state the broker's adapter does not map, and a lookup that matches and shows it rejected with nothing filled | It stays `InDoubt`, and the decision halts naming both stored answers, because a fill never shrinks, an end never changes, and an unmapped state may hold a fill. The account stays halted while the broker answers so, and the owner rules on it |
| One row that matches, and a lookup that matches and shows the order in any other state | The `ack` is journaled with the lookup's bytes, and recover goes on to read the order's fills like any other. An expired copy is left to sync, which reads the fills the book checks an `expired` against |

An order absent from a whole list stays `InDoubt` until its time in force has run out, because a request sent just before a crash can still arrive. The journal's fold refuses a `lost` whose list was asked for too early, and one of an order the journal shows a list held before. A list can also show a row and leave no entry that says so, such as one whose lookup then failed. So before execution gives an order up it checks the broker's answer to the submit and reads back every stored read of the broker, as [An order the broker once showed is never given up](#an-order-the-broker-once-showed-is-never-given-up) says. A list that fails or stops early settles no order's state and halts new orders, a row already read serves the kill switch's cancel by the row's broker id and no other cancel, as [What is built of the pull](#what-is-built-of-the-pull) says, and a row or an answer that disagrees with the `sending` entry halts, as design.md's `### Orders the platform did not send` says. Alpaca, the broker for paper and for live, names both ids in its [list of orders](https://docs.alpaca.markets/reference/getallorders-1), which returns at most 500 orders a call. The adapter pages through it by `after` for the first page and `after_order_id` for each page after, 500 at a time, since Alpaca refuses the two together.

A broker that takes no client order id gets an adapter that pairs on the order's details instead. It takes a row the journal has not mapped, matching the order's instrument, side, quantity and type inside the same window. That match is close to unique, because an account holds one portfolio, one holder of the lease sends, and the gate refuses a second order beside one in doubt. The journal's mapping stands in for the stamp there, and more than one match halts. This adapter is designed and not built, and it passes the broker suite before any such broker is used, on the terms design.md's `### Orders the platform did not send` gives.

Alpaca's [order reference](https://docs.alpaca.markets/reference/postorder) does not say whether it refuses a second order with the same client order id, so nothing here relies on that, and [#513](https://github.com/l3a0/ithildin-runtime/issues/513) measures what Alpaca answers to a repeated id on the paper account, as a second line of defence.

## When something is wrong

Hard limit 3 says missing input means stop, not flatten. One firm's execution
server rebooted before its alpha server, read "no signals" as "hold nothing",
and sold most of its book. The [charter](../team-charter.md) cites it at L4690, a
Kindle location in the owner's highlights of Narang's *Inside the Black Box*.
Each diagram below is one way a day goes wrong, and each ends with no new orders and the positions left as they were, apart from a broker's own trade, where the close after a broker's trade under [A fill is measured from the decision](../design.md#a-fill-is-measured-from-the-decision-and-a-position-depends-on-a-market-it-does-not-control) can close the whole position.

Every halt takes the same route.

1. The worker that finds the problem writes a halt as its decision result,
   with the reason, in place of its outputs. A capturing stage stores what it
   read first, and its halt names that file.
2. Every worker downstream finds that halt as its input's result, writes its
   own halt naming it, skips the decision and goes on to its next one.
3. Execution's read after the close, the daily report and the comparison with a replay of the same day page their own halts, so no decision's ping waits for them. Monitoring reads every other component's results, journals every halt,
   raises an alarm on the halt that names no earlier one, once per reason in
   a run until a decision succeeds, and pings the
   heartbeat service. Its own halt on a store outage pages about once in each
   15-minute window instead, as [Monitoring tells the owner once](../design.md#rule-7-monitoring-tells-the-owner-once)
   says.

The same route runs in every mode, and the run goes on to its next decision,
which halts again if the cause is still there. A single crash is not a
failure: the host restarts the worker, which resumes from storage. A
failure is a missed deadline, a heartbeat stopped for longer than the limit set on [#11](https://github.com/l3a0/ithildin-runtime/issues/11), or
none of a component's instances healthy, and it takes the same route. The supervisor
writes the halt as the failed worker's result, stores a halt of the whole run, whose event reaches every worker, writes a halt for every decision left in the plan, and monitoring reports.

### A missing or stale bar

The figure below is a C4 dynamic diagram.

```mermaid
sequenceDiagram
    participant D as Data
    participant X as Execution
    participant F as Blob store
    participant M as Monitoring
    participant J as Journal
    participant L as Alert channel

    D->>F: stores the snapshot as read
    D->>D: finds GLD fresh and USO missing
    D->>F: stores a halt as data's result, reason<br/>"USO missing for the decision",<br/>naming the stored snapshot
    F-->>X: sends an event: data's result is a halt
    X->>F: stores halts as execution's recover and send results,<br/>naming data's
    F-->>M: sends an event: data's result is a halt
    M->>J: journals the halt
    M->>L: raises the alarm
    Note over D,M: No model reads a snapshot. Execution sends no order.<br/>Positions stay as they are.
```

A stale bar takes the same path. Stale means the newest bar is older than the
decision time allows, which is how a feed that stopped looks when it keeps
answering. Data reports the gap and never fills it with the last close.
The charter gives the risk engineer the halt on stale data, and the lag a
sealed daily bar may have is 0 sessions. A decision at close−20 reads the bar of
the session before, and one at the close reads that session's own, so any lag
is a session that should be there and is not. A captured bar arrives after its
session's close, so on captured bars a decision at the close halts as stale. Data applies that rule, and
[How a quote is judged](03-context-and-scope.md#how-a-quote-is-judged) says how
old a quote may be.

An empty answer halts the same way. If the alpha model writes a forecast file
with no entries and no "trade nothing" mark, portfolio construction halts rather
than reading the silence as a target of zero. It halts on the mark too, because
a target portfolio has no form for holding every position, and no alpha model
writes the mark in slice 1. A flat position is a forecast
with direction 0, never a missing forecast. The one exception to this is hard limit 3's first, a forecast late at portfolio construction's deadline, under its written age, which the owner sets and which starts at 0, as the [2026-11-06](../design.md#2026-11-06) entries in design.md record.

### A restart before the data is ready

The figure below is a C4 dynamic diagram.

```mermaid
sequenceDiagram
    participant V as Supervisor
    participant X as Execution
    participant B as Broker
    participant J as Journal
    participant D as Data
    participant F as Blob store
    participant M as Monitoring
    participant L as Alert channel
    participant ML as marketlake's bucket

    Note over V: The machine rebooted. Yesterday's execution worker died<br/>after it journaled the sending entry<br/>and before the broker answered,<br/>so yesterday's supervisor halted that run.
    V->>F: is the kill switch blob absent?
    V->>F: finds yesterday's run halted, with no stop
    V->>F: holds every strategy until a person clears the hold
    V->>F: records this start, from which<br/>the start's 15 minutes count
    V->>F: writes the run's plan once
    V->>V: writes the local release file
    X->>F: polls until the plan is stored and the local<br/>release file names this run
    F-->>D: sends an event for the plan
    F-->>M: sends an event for the plan
    par
        X->>X: starts its receive loop, which serves<br/>the kill switch and beats
        X->>J: which order did an earlier session leave unsettled?
        J-->>X: returns yesterday's order, sending with no answer
        X->>J: journals the order as in doubt
        X->>B: lists the broker's orders, starting from before that order's send
        B-->>X: returns this client order id,<br/>under the broker's order id
        X->>B: looks up by the broker's order id
        B-->>X: answers that the order is acknowledged
        X->>F: stores the answer
        X->>J: journals the read that names the answer,<br/>then the broker's answer
    and
        D->>ML: lists the day's segments and reads the newest
        ML-->>D: answers with no row captured<br/>15 seconds before the decision
        D->>F: stores the snapshot, then a halt as data's result,<br/>naming each prefix and what it listed
    and
        loop on each tick
            V->>J: is an earlier session's order still unsettled<br/>15 minutes after the run's first start?
            J-->>V: answers that none is
        end
    end
    F-->>X: sends an event: data's result is a halt
    X->>F: stores halts as execution's recover and send results,<br/>naming data's, without sending
    F-->>M: sends an event: data's result is a halt
    M->>J: journals the halt
    M->>L: raises the alarm
    Note over V,L: Execution never sends before the data is ready
```

Where the start's lookup does not settle the order, the supervisor's tick finds it still unsettled once the 15 minutes have passed. It then halts the run and pages the owner, naming the order.

The restart runs the same first phase as any trading day.

1. The supervisor holds every strategy, because yesterday's run halted rather
   than stopped. The hold stands until a person clears it with `ithildin halt
   clear`, so nothing is sent today until then.
2. Execution's start looks up what an earlier session left unsettled, by asking
   the broker about each order rather than sending it again. It waits until its
   receive loop has started the handler that serves the kill switch, so a slow
   broker holds back neither a cancel nor the heartbeat. It looks up an order
   left `Sending` or `InDoubt`, an order left `CancelSent`, and a cancel the
   kill switch sent by the broker's id, and it sends nothing, clears nothing and
   pages only a fault, such as a store that stops answering, or an order it
   gives up as lost. An order of the run's own day is left to its decision. Once those lookups end,
   the start takes over each of the run's own send stages whose result is already
   stored and whose claim names a runner that is gone, sending no new order and
   cancelling only an accepted leg whose partner was not accepted, and paging
   each such cancel, as
   [Who takes over a dead send stage](../design.md#rule-9-fifth-item-who-takes-over-a-dead-send-stage)
   says. That covers a halt the supervisor stored first, which the loop never
   hands out again. On a VM that replaced another, the old VM may not have ended
   yet, so execution looks again every 20 seconds until the process ends, and
   takes such a stage over once the Auto Scaling group has ended the old VM,
   unless a later decision has come due by then. No takeover cancels a leg once
   a later decision's send has read the account, or sends one order more than 3
   cancels.
3. The supervisor gives that start 15 minutes, `START_SETTLE_LIMIT`, counted
   from the run's first start record, so a restart of the supervisor gives an
   order no second wait. Until then it leaves out an order planned before the
   run's day, and after it, it halts the run on one still unsettled, as on any
   order past its deadline. An order of the run's own day keeps its own
   deadline throughout. A decision that runs inside the 15 minutes halts
   before it sends on most of what is left unsettled, through checks that
   were there before the start was:

   - An order of a decision left `Sending` or `InDoubt` halts recover,
     whose own lookup leaves it unsettled. Recover settles no contract-suite
     run's order.
   - A contract-suite run's order left `Sending` or `InDoubt` halts the
     send stage's check of the account's book, and the gate refuses its
     instrument.
   - An order that the broker's whole list omits once its time in force has
     run out is given up as `Lost` and pages, by the start's lookup or by
     recover's, and halts nothing, unless the journal or a stored read shows
     the broker had it, which keeps it `InDoubt`. An earlier session's order
     for the day ran out at midnight in New York, so the start gives it up
     before any decision. If the
     order had in fact filled, its fill halts as unmatched, as [What halts
     as unmatched](#what-halts-as-unmatched) says.
   - A cancel left `CancelSent` halts recover's comparison with the broker
     where the broker no longer lists the order, and the send stage's check
     for a cancel still pending where it does.
   - A cancel by the broker's id halts nothing where the broker no longer
     lists its order and a lookup of its id fails. The send then goes out on
     a broker read that holds no such open order, and a fill of that order
     halts the next read as a fill the journal did not expect.

4. Data finds no row captured by the cut, 15 seconds before the decision time,
   in the segments marketlake has uploaded, stores its snapshot and halts, so execution's recover stage,
   which waits for data's result, halts too.

Once the start has settled the order, `ithildin halt clear` resumes each
strategy. An order given up as `Lost` asks for a look at the broker's site
first, as its page says. Where the earlier run stored its stop
instead of halting, nothing is held. The run then goes on, a decision halts on
what step 3 says, and the supervisor halts the run on an order still unsettled
once the 15 minutes have passed.

The order in which the processes come up no longer matters. Execution may
start before data, as it does here, but it sends only what a target
portfolio asks for, and that cannot exist until a snapshot does. The charter
gives the operator the startup order: execution may send an order only once
every upstream worker has written a decision result that lists outputs, not a
halt, for the decision. Above a written age of 0, hard limit 3's first exception covers a strategy's late forecast.
The pipeline makes that order something the platform cannot get wrong. "Not ready" is a halt, never an empty forecast.

### The risk gate refuses an order

The figure below is a C4 dynamic diagram.

```mermaid
sequenceDiagram
    participant X as Execution
    participant J as Journal
    participant B as Broker
    participant F as Blob store
    participant M as Monitoring
    participant L as Alert channel

    X->>J: journals the intent, buy 900 USO
    X->>X: runs the risk gate check
    X->>J: journals the refusal with the limit, the value and its bound
    X->>F: stores a halt as execution's send result,<br/>reason "over the maximum position"
    F-->>M: sends an event: execution's result is a halt
    M->>J: journals the halt
    M->>L: raises the alarm
    Note over B: The broker never sees the order
```

The gate has a second way to stop an order. An input that is absent, stale or
invalid raises a halt rather than a refusal, and every halt comes before every
refusal. So a refusal never hides such an input, apart from a stop whose state
could not be read, as
[What halts and what refuses](05-building-blocks.md#what-halts-and-what-refuses)
says. Execution then journals the
order `Abandoned` with the reason and halts the decision.

A refusal is final, and execution halts rather than sending the rest of its
orders, because portfolio construction sized the rest assuming this one would
go through. Nothing resizes the order to fit either, since an order cut down
to pass the risk gate is a trade nobody chose. Clearing the halt sends nothing more for that decision. The gate is asked about the whole plan before any order of it is journaled, so a refusal there sends neither leg of a pair. If the check right before a pair's second leg refuses it after the first was accepted, the send stage cancels the accepted leg before the decision halts, as for any pair left with one leg. The cancel aims to land before the cancel cutoff, and one that goes late is still sent and its refusal journaled. The next decision plans again from the book. On a shadow or paper account, holding
the account after a refusal until a person clears it waits for a strategy
that decides minutes apart, as design.md's
`### Strategies, schedules and decisions` says. A refusal on live holds until the owner clears it, once the rest of that rule is built. Today no refusal writes a hold, so it stops its own decision alone, as [Rule 7: a halt is final for its decision](../design.md#rule-7-a-halt-is-final-for-its-decision) says.

#### The daily loss stop

A day's loss past a set limit has to end new trading for the account, and a price that recovers must not start it again. So the stop works through the same risk gate, and once it fires it holds until a person clears it.

#### How the day's loss is measured

The day's loss is the account's valuation at the prior session's official closes, V, less the book's cash and each position at its mark. V and the book are the strategies' own, so the day's loss leaves out a contract-suite run's share and cash. The run's own bounds hold it instead: it holds one share, the gate checked its order against the hard caps and recorded its worst loss, and the runbook has the share sold before any strategy is switched on again. A fee counts as a loss. So does a fall on an ex-dividend date, and the payment, journaled on a later session, then hides that session's loss by its size. That gap stays open. Massive's dividend records, at its `/stocks/v1/dividends` endpoint, read on 2026-11-24, held none for GLD or USO and some for SPY, which the shadow run on [#16](https://github.com/l3a0/ithildin-runtime/issues/16) reads.

The mark is the midpoint of the instrument's quote, or its newest daily bar's close where the snapshot holds no quote of it, through `core.mark`, which the alpha model's signal reads and portfolio construction sizes with too. A split on the decision's own day leaves V and the bars before it and the quote after it, and the signal, the size and the day's loss read that step. The flag on a midpoint that moved is the only check on the prices that sees it. It halts nothing and misses a step within the written multiple, which [#46](https://github.com/l3a0/ithildin-runtime/issues/46) holds. Six gaps halt rather than read as no loss.

1. The valuation is missing, or is of any session but the one before the decision's. A decision at the close reads a snapshot that holds both sessions' bars, and V at that day's close would read a loss of zero.
2. The valuation was replayed past the book.
3. A held instrument, or one with an open order, has no quote and no bar later than V's session, or has a bar of a session later than the decision's or one that ends or was knowable after the decision.
4. An instrument's price is missing, stale, of unstated kind or not above zero, or its quote has any fault [How a quote is judged](03-context-and-scope.md#how-a-quote-is-judged) lists, or its quote's older stamp is at or before V's close, or it has a quote beside a bar of the decision's session. Once any instrument is priced, any other of the snapshot that is not fresh halts too, as [`Snapshot.require_fresh()`](05-building-blocks.md#snapshotrequire_fresh-is-how-a-module-refuses-a-gap) says.
5. Something other than the platform's own fills, a fill an `outside_fill` brought in, or a broker record [on the closed list](../design.md#strategies-schedules-and-decisions) moved the book's cash or a position after the valuation, such as a deposit or a person's override.
6. A position was corrected after V's session closed, whether or not V was built since, such as by a split's restatement. Marked at that session's close, the restated position would hide a loss.

The price of the last two is no trading for the rest of that session.

#### When the stop is tested

The send stage runs the stop's test on every decision that reaches it, before any order is planned and with no order needed. So a decision that plans no order still tests the stop. A decision that halts first still runs the test before it ends, as step 3 of [Prepare, once per decision](#prepare-once-per-decision) says. The test reads each strategy's stop from its own `[risk]` section and the caps blob's `loss_stop`, and no output of the risk stage, so a halted risk stage or a fault in a field the loss never uses leaves it readable. Every verdict carries the same reading, so a loss found while an order is checked counts too, whichever limit the verdict names.

Two kinds of decision leave the day's loss untested.

1. One whose loss cannot be read at all, such as one whose data or recover halted, or whose caps blob holds no usable `loss_stop`. Such a decision holds the account under the cause `loss_unread` until a person clears it, on the hold [#309](https://github.com/l3a0/ithildin-runtime/issues/309) built, on shadow and paper as on live, wherever the caps hold that cause, and its halt says the day's loss could not be read. A decision whose sync halted on a difference, an order in doubt or an entry that moved the book holds the same way where the loss reads inside its stop, because that reading proves nothing on a book that may differ from the broker's. A sync that halted because its read of the broker failed or came back short compared nothing, so it holds nothing for the loss, and the next decision reads the broker again before it sends. Caps that set `release_needs_blob` to `false` and list `holding_causes` without the cause halt the decision alone. An account whose journal holds no `sending` entry holds nothing, because it has sent no order to lose on. A settle inside the reading that halts holds whether or not an order was sent, a store that did not answer that settle included, because the reading then never reaches the journal's `sending` entries. A fault that another cause already held writes the loss's hold beside it, because that cause's halt never says the loss could not be read, so it takes two clears.
2. One where a store does not answer, at the halt or at the reading, other than a settle inside the reading and the reading at the claim's halt of a decision with no `decision` entry. The outage pages, and the decision fires and holds nothing more, since the store could not take a hold either. A journal that does not answer at the claim is one of these, because the claim cannot tell then whether a plan exists.

The stop has a stated limit: no decision tests the price move from close−20 to the close.

#### What happens when the stop fires

A fired stop latches, which means it stays fired whatever the price does next. It takes four steps. Execution takes the first, `OrderPath` the second, the gate the third and a person the fourth.

1. The first time the send stage's test, or any verdict, reads the day's loss past the stop, execution records the firing and halts the decision, unless the order it was checking is one its close entry covers. No order follows a firing until a person clears it, across a failed write and a restart, apart from the one exception [Which orders a stop refuses](#which-orders-a-stop-refuses) names.
2. `OrderPath` reads the stop's state before every new order, as it reads the switch, and hands it to the gate. The submit reads it again just before the broker's call.
3. The gate refuses every new order while a firing stands, across sessions and apart from that exception, so a price that recovers never resumes trading on its own.
4. `ithildin stop clear --account <a> --fired <entry> --reason <why>` journals the clear of the firing the person names and then deletes the blob. On a live account only the owner may, and on shadow and paper the operator may too, as the charter's owner and risk engineer sections say. The command lives in `runtime/ithildin/clears.py`.

The figure below is a C4 dynamic diagram.

```mermaid
flowchart TD
    fire["Step 1: execution finds the day's loss past the stop,<br/>records the firing and halts the decision,<br/>unless the order is of a close after a broker's trade"]
    read["Step 2: OrderPath reads the stop's state before every<br/>new order and hands it to the gate"]
    refuse["Step 3: the gate refuses every new order,<br/>apart from the close after a broker's trade"]
    clear["Step 4: a person runs ithildin stop clear,<br/>which journals the clear and then deletes stop.json"]
    fire --> read
    read --> refuse
    refuse -->|"the price recovers, or a new session opens:<br/>the firing stands, so the gate keeps refusing"| read
    refuse -->|"only a person ends it"| clear
```

##### Where a firing is kept

A firing is kept in three places, and any one of them alone reads as fired. `execution/latch.py` writes and reads all three, and `ithildin stop clear` writes the same entries and the same blob before it clears a firing, through the one decision `journal/stop.py`'s `owed` makes for both. The latch holds a blob S3 does not take until it is stored, while the command writes once and a rerun goes on, and only the command deletes a cleared firing's leftover blob.

**Table:** The three records of a firing

| Record | What it is | When it is written | When it goes |
| --- | --- | --- | --- |
| Memory | The firing, held by the account's `Latch` | Before any write | Once the journal holds the firing |
| The journal | A `stop_fired` entry, its `stop_stored` and a `stop_cleared`, and any `verdict` that read the day's loss past its stop | First | Never. A `stop_cleared` covers the firing |
| The blob | `accounts/<account>/stop.json`, created with a create-only write as the kill switch is | Second, through `core.Storage`, which holds a blob S3 does not take and keeps the process alive until S3 stores it | When a person's clear deletes it |

A blob that cannot be read reads as unreadable, whatever the other two say, because an unreadable stop holds the close after a broker's trade too. So does a blob whose bytes hold no firing of this account, such as an empty one. For that blob `ithildin status` and the dashboard still name the entry to clear, where the journal holds one. Deleting the blob by hand clears nothing, because the journal keeps the firing.

##### How a firing is written

1. Hold the firing in memory, with a fresh random id that its entry and its blob both carry. S3's tag is a hash of the bytes, so the id keeps two firings on one reading from sharing a tag. It is counted under the lock the submit marks its call under, and the submit compares the count its checks began with, so no firing of this process falls between the last check and the broker's call. A firing of a second process takes no lease and lands in the journal, which the submit's checks read again, so a firing another process stores between this one's two checks stops its order, as `test_a_loss_stop_another_instance_fires_between_the_two_checks_stops_the_send` holds.
2. Journal `stop_fired`, unless a firing stands already. That firing covers this reading, and nothing more is journaled for it.
3. Create the blob. Any blob already at the key stands for it.
4. Journal `stop_stored` with the blob's tag. A tag that a covered firing's `stop_stored` names belongs to a clear between its entry and its delete, so the new firing stays unstored until that blob is gone.

Each step runs whether the one before it failed or not. The alarm on the reading goes out first, so an outage that holds the writes does not hold the page. Each settle of the order path, before every send, hold, ask and loss, completes what is missing. It journals a firing held in memory, gives a past `verdict` that stands alone its `stop_fired`, gives a firing its blob and its `stop_stored`, and journals a firing for a blob no entry names. It lets go of a blob `core.Storage` holds once nothing needs it, so a held copy is not stored after a clear. A stage's own settle leaves the latch alone, so a blob S3 will not take holds up no read of the broker. The worker's last settle tries the firing once more, and names it among what it owes if the journal has not taken it. Its pages then tell the owner to pull the account's kill switch at once, because the host restarts execution on its own.

The price has three parts.

1. A settle with nothing owed costs one listing of the journal and one `head` of the blob, each tried once, before every order.
2. A crash while S3 refuses both the entry and the blob loses the firing, since the process held it alone. A clean end does not, because the receive loop keeps the process alive until S3 stores the blob, and the restarted worker reads that blob as fired. A host that kills the process first, such as at the unit's stop timeout that [#11](https://github.com/l3a0/ithildin-runtime/issues/11) sets, loses it as a crash does. The claim rests on the worker's loop and its account holding one storage contract, which the entry point [#200](https://github.com/l3a0/ithildin-runtime/issues/200) builds. A blob first held at the worker's last settle, after the loop has ended, keeps no process alive either, and the alarm whose reason names the firing, in the VM's journal, is all that survives it.
3. A crash while the journal refuses a firing and a clear is mid-delete loses that firing too.

##### When a clear counts

The journal's fold works out the state from those entries.

1. A `verdict` that read the loss past its stop belongs to the firing standing when it was journaled, or else to the first `stop_fired` after it. Until one comes it stands alone, as fired.
2. At most one firing stands, so a second `stop_fired` while one stands is refused.
3. A `stop_cleared` names the standing firing, and is refused unless that firing's `stop_stored` comes before it. A future number and a covered firing are refused too. So a clear counts only where a blob was stored for someone with the right to delete it.

The command, in `runtime/ithildin/clears.py`, first checks that every release still running reads `stop_cleared`, and then takes four steps.

1. Where the blob is a covered firing's, an earlier clear's delete did not land, so it deletes that blob on its tag and journals nothing. Where no firing stands, it stops there.
2. It completes the firing as the order path's settle before each send does, and stops unless the firing then has its `stop_stored`. It stops too where the firing that stands is not the entry `--fired` names, or was journaled after the run began, such as one it journaled itself from a verdict or a blob no entry named or one a worker journaled while it ran, so a person reads why it fired and a run naming that entry clears it.
3. It journals `stop_cleared` with the person's reason and the caller's ARN.
4. It deletes the blob with `If-Match` on the tag the firing's `stop_stored` names.

A worker's journal credential can still write a `stop_stored` and a `stop_cleared`. [#11](https://github.com/l3a0/ithildin-runtime/issues/11)'s open question on which kinds each credential may write covers that, and a test fails any module under `src` but the command's own that builds a `stop_cleared`.

##### A rerun reads the decision's own loss

The send stage reads each strategy's loss twice: at the decision's own time, from its stored inputs, and then at the clock's time, from a judged reading. A rerun after the close so fires on the decision's own loss, where the gate's check of the clock against the session's close would halt first.

Where the send stage takes a gone runner's stage over, or halts on another call's claim in a process built with no runner, and the loss cannot be read and the journal holds no `decision` entry of the decision, the stop fires with no reading, with the exceptions step 1 of [Prepare, once per decision](#prepare-once-per-decision) names. The call that claimed the decision may have read the loss past its stop and died before its firing was stored, and only a `decision` entry proves the loss was read inside its bound. The price is a stop a person clears after a rerun whose first call halted before its loss and could not store that halt, and after a runner that died before it read the loss. Where an input kept the loss from being read, the rerun also holds the account under `loss_unread`, at the same key the first attempt's hold has, so one hold stands for both. A second instance that finds a live runner's claim waits for that runner's result instead, and fires the stop only on a reading past it.

#### Which orders a stop refuses

A fired stop has one exception. The close after a broker's trade closes a whole position once the broker has made a trade of its own, under [A fill is measured from the decision](../design.md#a-fill-is-measured-from-the-decision-and-a-position-depends-on-a-market-it-does-not-control). A forced close and a large loss can arrive on the same day, so the stop has often fired by then. The gate lets an order of that close past a fired stop, and past a day's loss that reads past its stop, only where the `close` entry that plans the order covers it. The send stage writes that entry after it reads the day's loss, as [What the first slice builds of these steps](#what-the-first-slice-builds-of-these-steps) says.

##### When a close entry covers an order

An entry covers an order when all three of these are true.

1. The order's strategy is the entry's.
2. The order equals one of the entry's orders in every field.
3. The order only reduces, as `core.classify` judges it with every working or unanswered order counted as filled. It takes neither the strategy's leg nor the account's position in that instrument past flat. So a close that would add to the account, because another strategy holds the other side, is not covered.

`OrderPath` finds the entry as the order's own plan in the journal, so no caller supplies one, and no mark on an order grants anything. An order whose entry does not cover it is refused on `close_entry`, whatever the stop says, so the refusal names the real cause.

**Table:** What the gate does with each state of the stop

| What `OrderPath` found | The stop's state | A decision's new order | An order its close entry covers |
| --- | --- | --- | --- |
| No firing stands | `ABSENT` | Passes this check | Passes this check |
| A firing stands | `FIRED` | Refused | Passes this check |
| Whether one stands could not be read | `UNREADABLE` | Refused | Refused, and the decision halts |

A failed read must not open the exception, so an unreadable stop holds the close too. Anything but an answer that no firing stands stops a decision's order, and the state `OrderPath` hands the gate keeps fired and unreadable apart.

Of the loss stop's checks, a covered order goes past those two and no other. Every limit still refuses it, and it then ends `Refused` on the limit that refused it. A loss that cannot be computed, the kill switch, and every other halt and control hold it as they hold any order. The two that do not are the switch-off its own trade made and the retiring check's halt at its limit, as [A fill is measured from the decision](../design.md#a-fill-is-measured-from-the-decision-and-a-position-depends-on-a-market-it-does-not-control) says.

##### Which firings still hold a close

A firing that is wholly stored never stops a covered order. That means its `stop_fired` entry, its blob and the `stop_stored` entry that follows them. One that lands late can take the journal number the order's `verdict` or `sending` was to have, as any entry can, and the close then waits for the next decision. Three things do stop a covered order.

1. This process holds a firing the journal has not taken.
2. The store would not take one of a firing's three writes when the account last settled, or when the order's own check fired the stop.
3. The blob, `stop.json`, cannot be read, or its bytes hold no firing of this account.

A blob that does read never stops a covered order, even one that a person's clear left behind. It still stops every other order. The price is that a close waits while the store refuses a firing's writes.

**Table:** The five places the order path meets a fired stop, and what each does

| Place | A decision's order | An order its close entry covers |
| --- | --- | --- |
| The gate's answers for the whole plan, before any order goes | Fires the stop on a loss past it, pages and ends the plan | Fires and pages where no firing stands, then keeps the gate's answer |
| The gate's answer for one order, step 7 of its send | Journals the verdict, fires the stop on a loss past it and halts | Fires and pages where no firing stands and asks the gate again, then journals the verdict |
| The last check's read of the journal | Halts on a firing that stands | Halts only on a firing this process holds |
| The last check's read of `stop.json` | Halts on a blob that is there or cannot be read | Halts only on one that cannot be read or holds no firing of the account |
| The test under the lock, just before the broker call | Halts where this process has held a new firing since the checks began | Halts only where this process still holds one |

##### Why a close's firing comes before its verdict

A covered order's own check can be the first to read the day's loss past its stop. The order path then pages, journals the firing and asks the gate again, so the firing's entries come before the order's `verdict`. Journaled after it, they would sit between the `verdict` and the order's `sending`, and the send needs those two side by side.

While a firing stands, no check of a close pages again, however many legs read the loss past its stop. A covered order raises no halt to carry the words of a page the channel did not take, so that page is kept and the account's next settle sends it.

#### Why slice 1 only stops

[#7](https://github.com/l3a0/ithildin-runtime/issues/7) lists the limit as "an automatic unwind and stop". An unwind is itself a trade, so slice 1 stops only, and [#124](https://github.com/l3a0/ithildin-runtime/issues/124) holds the unwind.

### The book and the broker disagree

The figure below is a C4 dynamic diagram.

```mermaid
sequenceDiagram
    participant X as Execution
    participant M as Monitoring
    participant F as Blob store
    participant J as Journal
    participant L as Alert channel

    X->>F: stores the account file as read
    X->>X: reconciles: the book holds 100 USO,<br/>the broker holds 90 USO
    X->>F: stores a halt as execution's recover result, with both<br/>positions, naming the stored account file
    F-->>M: sends an event: execution's halt
    M->>J: journals the halt
    M->>L: raises the alarm
    Note over X,L: No model reads a book until a person<br/>explains the difference
    Note over X,L: Once the owner confirms a fill as the broker's<br/>own trade and a person clears the kill switch,<br/>the next decision closes what is left
```

Execution trades the difference between a target and the book, so a book the broker disagrees with sends the wrong order. So the platform compares the two, and a difference it cannot explain halts trading until a person has.

#### Who compares the book with the broker

Execution's recover stage compares the broker with the whole account's book before a decision trades, the sum of the strategies' books with a contract-suite run's orders, fills and cash added, through `core.reconcile`, which [One function lists the differences from the broker](05-building-blocks.md#one-function-lists-the-differences-from-the-broker) describes. A monitoring stage that compares them again, through the same function, is [#11](https://github.com/l3a0/ithildin-runtime/issues/11)'s and not built yet.

The comparison covers positions, open orders and cash, exactly and with no tolerance. So an order the broker holds and the journal marks lost or abandoned halts the day it appears, not the day it fills.

#### What each difference leads to

A mismatch in a position means one of two things: a fill the platform never journaled, or a position the broker changed on its own. Both need a person. The table below lists each case and what it needs.

**Table:** What the platform does with each thing the comparison finds

| What the comparison finds | What the platform does | What a person does |
| --- | --- | --- |
| A fill the platform never journaled | Halts | Explains the difference |
| A position the broker changed on its own | Halts | Explains the difference |
| A split or an assignment, in shadow or on paper | Halts. An outside entry from the broker's own record releases the halt once it explains the whole difference and, for a split, its two records agree, under the rule that any difference from the broker halts trading ([Faults are expected](../design.md#faults-are-expected-and-the-platform-checks-itself-while-it-runs)). A split in captured bars halts every decision that reads bars of its instrument not already adjusted for it, once `data/splits.csv` holds it, and halts on the record's own checks before then. Three kinds still read as a move: one that moves the price by 1 percent or less, one that the step check passes and Schwab does not restate, a forward split under ten for seven or a reverse split whose rise is under 42.9 percent, and one inside a covered row's span that both vendor lists missed, as [the rule on splits](../design.md#a-backtest-names-what-it-could-not-have-traded-and-each-model-states-how-it-fails) says. Shadow's simulated broker and Alpaca's paper account restate nothing, so on both the book and the broker agree | Nothing for a split, whose halt stays until its two records agree. An assignment leaves its strategy off until a person switches it back on |
| A broker's own trade, such as a forced close or a buy-in | Halts until the trade is in the book, and pulls the kill switch when it journals the fill as one the platform did not send. The first decision after a person clears that pull closes what the broker left, and so does each later one while any is left, under the close after a broker's trade ([A fill is measured from the decision](../design.md#a-fill-is-measured-from-the-decision-and-a-position-depends-on-a-market-it-does-not-control)). | The owner confirms the fill as the broker's own with `ithildin fill confirm`, on every account, and a person clears the kill switch's pull. A person switches the strategy back on once it is flat |
| An order the broker holds and the journal marks lost or abandoned | Halts the day it appears | Explains the difference |
| A broker record of a type on the closed list, with its amount in range | Journals it with no halt | Nothing |
| A broker record that leaves a difference unexplained | Halts | Explains the difference |
| A record that repeats a record id with different content | Halts | Explains the difference |

The closed list of record types, and the four cases that halt, are in [Strategies, schedules and decisions](../design.md#strategies-schedules-and-decisions).

#### Who owns reconciliation

Reconciliation lives on [#11](https://github.com/l3a0/ithildin-runtime/issues/11). The charter has the trading systems engineer write it, so that role reviews it there.

### The kill switch and the dead-man check

The figure below is a C4 dynamic diagram.

```mermaid
sequenceDiagram
    participant P as Owner or operator
    participant K as ithildin switch pull, off the VM
    participant F as Blob store
    participant X as Execution
    participant B as Broker
    participant J as Journal
    participant M as Monitoring
    participant H as Heartbeat service
    participant A as Alert channel

    P->>K: pulls the kill switch
    K->>F: writes a new version of the kill switch blob,<br/>with this pull's entry beside the others
    K->>J: journals a switch_pull_named naming the version<br/>and the entry's name
    Note over K,J: An operator's pull on live writes no entry here,<br/>which issue 11 settles. The tool runs off the VM<br/>and raises no alarm itself
    F-->>X: sends the blob's event, to execution's queue alone
    X->>X: stops sending
    X->>F: takes the account's lease
    loop until a successful read lists no open orders
        X->>B: reads the account's open orders
        X->>J: journals the read as received
        loop each order the journal holds open or the read lists,<br/>with no cancel pending or in doubt
            X->>J: journals its cancel
            X->>F: is the lease tag unchanged?
            X->>B: cancels it by the broker's order id
            X->>J: journals its answer or its doubt
        end
    end
    Note over X,J: A cancel whose answer is lost is looked up first, and repeated only<br/>when the order is still working with no cancel pending.<br/>A pull sends one order at most 3 cancels, a refused one counting
    Note over X,J: The done entry also waits until a lookup has settled<br/>each journal order the broker no longer lists,<br/>and until no cancel by the broker's id is pending
    opt a whole read lists no open order and the journal holds none open
        X->>J: journals that the cancels are done,<br/>naming the switch version it read
    end
    opt a cancel is late or the pass met a fault
        X->>A: pages, naming the broker's own console
    end
    X->>F: releases the account's lease
    Note over X: A pass that has not journaled the cancels done runs again<br/>10 seconds later, whether or not it paged, and 2 seconds<br/>later when it waited on the lease another holds
    M->>J: reads each pull on its 10-second tick: are its cancels<br/>done within its deadline?
    M->>A: raises a second alarm if not,<br/>naming the broker's own site
    M->>A: pages that the switch was pulled and its cancels are done,<br/>once this run's done entry is there
    K->>J: reads once, two minutes after the pull<br/>or at the cancel cutoff, for the cancels-done entry
    K->>P: if it is missing or cannot be read,<br/>names the broker's own console,<br/>or on shadow says to pull again
    Note over M,J: The deadline is core.switch_deadline, which the tool<br/>reads too for a pull before the cancel cutoff
    Note over F,X: Every worker checks the switch when it starts and whenever an event wakes it,<br/>and execution right before every broker call

    Note over H,A: A decision that never finishes
    H->>H: gets no ping by the deadline
    H->>A: raises the dead-man alarm
```

The two cover different failures.

1. **The kill switch** is for a run that is alive and doing something nobody
   wants.
2. **The dead-man check** is for a run that is not alive at all, including a
   supervisor that died, since monitoring pings only as each decision's last
   step and at each ping-only entry of the plan. The check runs on the deployment's schedule, and its grace period has
   to exceed the longest chain of worker deadlines plus the report, or a slow,
   healthy decision alarms. It also has to stay under monitoring's one-hour
   withhold after a refused push, or the withhold does not take the check down.

#### How a pull cancels

Pulling the kill switch cancels every resting order in the account, stamped or not.

##### What the kill switch is

The kill switch is a command, not a running process. It creates a blob at one key per broker account, and every worker reads that blob. The split of the kill switch work is on [#11](https://github.com/l3a0/ithildin-runtime/issues/11).

##### What happens after a pull

1. The blob's S3 event reaches execution's queue alone. Monitoring reads each pull from the journal on its watch's 10-second tick, and pages where execution's done entry has not come by `core.switch_deadline`. That is the moment the tool reads at for a pull before the cancel cutoff. Monitoring gives the whole 2 minutes to a pull at or past the cutoff, or one the session table cannot place, where the tool names the broker's site at once, and counts a pull stored before the run's start from that start, as [Rule 10: the kill switch is a blob](../design.md#rule-10-the-kill-switch-is-a-blob) says.
2. Whichever execution instance receives that event takes the account's lease. The lease is free after at most one order in flight, since the send stage's lookups of an order it sent take no lease, or the pass waits on it and the loop's ticker tries it again every 2 seconds, as [Who may send](../design.md#rule-9-who-may-send-the-accounts-lease) says.
3. That instance cancels every resting order in the account, stamped or not, through the order path and by the broker's order id: the union of the orders the journal holds open and the orders the broker lists, so an empty or failed answer never reads as nothing to cancel. Each cancel is journaled before it is sent and checks the lease's tag just before its broker call. A cancel whose answer is lost is looked up first, and repeated only when the lookup shows the order still working and no cancel pending, and a refused cancel is sent again, at most 3 cancels an order in one pull, as [Rule 10](../design.md#rule-10-the-kill-switch-is-a-blob) says. An order in doubt is looked up first, and cancelled once the lookup acknowledges it. A row of one the lookup leaves in doubt is cancelled by the row's broker id alone, and the order stays in doubt. It reads the broker again, and cancels each order a later read lists that has no cancel pending or in doubt, until a successful read lists no open orders. It journals that the cancels are done only once that read lists none and a lookup has settled each journal order the broker no longer lists, as [Rule 10](../design.md#rule-10-the-kill-switch-is-a-blob) says. If that entry is not journaled by the pull's deadline, monitoring raises its second alarm, and once the entry is there, in the run whose execution journaled it, monitoring pages that the pull's cancels are done, as [Rule 10](../design.md#rule-10-the-kill-switch-is-a-blob) says.
4. `ithildin switch pull` reads the journal once, two minutes after the pull's stored time or at the session's cancel cutoff where that comes first, for a done entry naming the pull's version or any version stored after it, since another cause's pull or clear writes a later version that the pass serves in its place. It names the broker's own console when no such entry is there or the journal cannot be read, or on shadow, whose simulated broker has no console, says to pull the switch again and tell the owner if that fails the same way, as [Rule 10](../design.md#rule-10-the-kill-switch-is-a-blob) says.

Monitoring's report of each decision, which [#11](https://github.com/l3a0/ithildin-runtime/issues/11) holds and has not built, says the switch is set.

##### What is built of the pull

[#237](https://github.com/l3a0/ithildin-runtime/issues/237) builds the pass with [#150](https://github.com/l3a0/ithildin-runtime/issues/150)'s first two items, in `execution/switch.py`, and [#305](https://github.com/l3a0/ithildin-runtime/issues/305) adds steps 3 and 5. The receive loop keeps one handler of each execution instance for it, and for nothing else, so the sync thread runs beside the loop instead, as [What the sync thread does between decisions](#what-the-sync-thread-does-between-decisions) says. The loop runs the pass at every start before the run's stop and on each event of the switch's key, holds the event's message until a pass is done, lets it go at a drain once the pass is done or 30 seconds have passed, apart from execution's longer stop timeout, and runs the pass again on its ticker: 2 seconds after a wait on a held lease, a pass that met a fault before that wait included, and 10 seconds after any other pass that is not done or that met a fault, as [Rule 10](../design.md#rule-10-the-kill-switch-is-a-blob) says. One pass goes in eight steps.

1. It reads the switch's blob, whose tag and stored time name the pull, since two pulls of the same bytes can share a tag, and an absent switch ends the pass with nothing journaled. Where the run's plan holds no decision, no broker can be built. On paper, a pass whose read of the broker key fails builds no broker either, so it cancels nothing, and the loop runs it again on its ticker, as [Keep the order path isolated](../design.md#keep-the-order-path-isolated) says. `ithildin switch pull` then finds no done entry when it reads the journal, and names the broker's own console. On a day with no session, such as a weekday market holiday, a pull the journal already holds done, with no order open since, ends the pass done. Any other pull, and any pull on an open day whose plan holds no decision, halts with "the run's plan holds no decision".
2. It reads the broker's open orders, stores them under `execution/switch` of the decision the broker is built for, in a folder named for the pull, at the pass's own time, and journals a `read` naming them.
3. It looks up each order the journal holds in doubt, through `OrderPath.settle`, so one the broker holds is acknowledged before the cancels. One the broker took and then rejected with nothing filled is journaled `Rejected`, so no cancel goes out for it, unless its list row shows a fill, or a state other than working, pending a cancel or rejected, which keeps it `InDoubt` and names it. One whose time in force has run out and that the whole list omits is left for step 7.
4. It cancels each order the journal holds acknowledged or partly filled, whatever the read listed, so a failed or empty list leaves none uncancelled. The limit of [Rule 10](../design.md#rule-10-the-kill-switch-is-a-blob) holds some back, checked under the lease. It sends no cancel of an order the pull has sent 3 cancels, counting each cancel whose cause names a read in the pull's own folder and each `row_cancel` of its broker id, nor, while no read of the pull's open orders stands, of any order with a refused cancel. A refused cancel goes again on the next pass. A cancel whose answer was lost goes again in the same call, under the same lease, where its lookup's stored copy shows the order working with no cancel pending, naming that lookup as its cause. An order whose cancel was refused before the pull's first read stood gets one cancel past the limit, however many instances run.
5. It cancels by the broker's id alone each row a read lists, whole or not, that no cancel by client order id reaches, as [What a cancel by the broker's id does](#what-a-cancel-by-the-brokers-id-does) says.
6. It reads the broker again where it cancelled anything, and looks up each order left `CancelSent`, and each row whose cancel by its id is pending, that a whole read no longer lists.
7. It gives up each order step 3 left for it, once the newest read came whole and listed no open order, no cancel is pending, and the journal holds no other order that has not ended. Until then the pass halts and names the order. It asks for the broker's list again and reads back what the broker showed since the order was sent, as [An order the broker once showed is never given up](#an-order-the-broker-once-showed-is-never-given-up) says, and then journals `lost` and pages. Reading back can take minutes on an order in doubt through a session of these passes, so it comes after every cancel.
8. It journals a `switch_done` entry naming the pull and the read, where that read came whole and listed no open order, the journal holds no order that has not ended, and no cancel by the broker's id is pending.

A cancel left `CancelSent`, which the broker answered as pending or whose answer was lost while the broker still lists the order, leaves the pass not done with no fault, so the loop runs it again, apart from the pass that spends a lost cancel's repeats on an order its lookups show working, which halts once. Once that cancel is past the deadline the supervisor's halt on an unsettled cancel reads, 2 minutes from the first `cancel` entry since the order last left `CancelSent` or the cancel cutoff where that comes first, the pass ends with `core.Overdue`. The loop then pages the order under a scope of its own, `execution.switch-cancel-late`, beside any fault the pass collects, with the step the supervisor's alarm gives under a pulled switch. The cancel may be the pass's own or one pending before the pull, such as a pair-keeping cancel, which the pass does not send again. A pass that waits on the lease another holds, before it reaches another order's cancel, still pages a cancel already late and each fault it met before the take, such as the halt on a lost cancel's spent repeats or a failed read of the broker's open orders. The loop wakes it 2 seconds later as it wakes any wait, so a lease held by a live holder cannot hold either page back. The pass judges a cancel late on the journal read again at the wait, so one the lease's holder settled meanwhile does not page.

A refused cancel below the limit leaves the pass not done with no fault, so the loop runs it again 10 seconds later and sends it again, and nothing pages meanwhile. The pass whose refused cancel spends the order's 3 cancels halts, naming the refusal, that no more go out and the broker's own console, as does every later pass of the pull. A cancel whose answer was lost and whose repeats are spent stays `CancelSent`, and where the last lookup still shows the order working the pass that spent them halts once, naming the broker's own console, later passes add nothing, and the late page still follows past the deadline. How long a pull waits when the instance that heard it stops serving it is [Rule 10](../design.md#rule-10-the-kill-switch-is-a-blob)'s.

##### What a cancel by the broker's id does

A cancel by client order id reaches only an order the journal holds acknowledged or partly filled. Three kinds of row a read lists have no such order, so the pass cancels each by the row's broker id alone, through `OrderPath.cancel_row`. A read that did not come whole still lists real rows, so its rows are cancelled too, and only the absence of a row waits on a whole read.

1. A row the journal does not hold, stamped or not, including one the sync kept as an `unmatched_order`.
2. A row of an order the journal holds ended or `Lost`, which ended before the read listed it. A row of an order that ended after the read, such as by the pass's own cancel, is left to the next read.
3. A row of an order the lookup of step 3 leaves in doubt. The row is not that order's acknowledgment, so the order stays `InDoubt`, blocked and counted, until a lookup settles it.

A row under an id the journal refuses gets no cancel, because a cancel keyed by that id meets the same refusal. The pass names it without its id and leaves it for the broker's own site. Only the kill switch's pass cancels any of these rows, and a pair's cancel or a plan's own reaches none.

Each cancel goes in four steps, under the account's lease.

1. On the journal read under the lease, the order path checks that the row is still one of the three kinds, that no `row_cancel` of the same broker id is pending, on any pull, and that the pull has not sent the order its 3 cancels, both kinds counted together. So a refused cancel of a row goes again on the next pass, and one whose answer was lost stays pending and pages at its deadline. The journal's fold refuses a second `row_cancel` of an id while one is pending, and a `cancel` of an order whose broker id one is pending on, as it refuses a cancel of an order already `CancelSent` other than the kill switch's repeat of a lost cancel.
2. It journals a `row_cancel` naming the broker's id, the read that listed the row, the attempt and the cause, and for the third kind the order in doubt.
3. It renews the lease, then asks the broker to cancel by that id. A take of a lease whose takeover is owed stores the takeover's list under the pass's own run, since the row is no order a decision planned, and journals the `takeover` before the `row_cancel`.
4. It journals the answer as a `row_cancel_answer`, which moves no order, keeping it in memory first, so an answer the journal does not take is tried again before the next send, as a cancel's answer is. An answer that is lost is looked up once by the broker's id, stored first with a `read` entry naming it.

**Table:** What each answer to a cancel by the broker's id comes to

| The broker answers | The answer's `outcome`, and what follows |
| --- | --- |
| A copy of the order under the id that says cancelled, expired, filled or rejected | `settled`, since nothing of the order is left open |
| A refusal with a copy that says working | `refused`, so the cancel is pending no more. The pass sends it again on its next run, until the pull has sent the order its 3 cancels |
| The cancel taken with no copy, or a copy that says working or waiting on a cancel | `open`, since the cancel is pending |
| No answer, an answer that is not plain bytes at a UTC time or is cut past the journal's limit, or an outcome that settles nothing | `open`, and the id is looked up once |
| No such order, a refusal with no copy, a copy of another id, or a copy in no known state | `open`, and the pass names it |

A `row_cancel` no answer has settled or refused is pending. Where a later whole read no longer lists its row, the pass looks the id up, stores the answer, and journals a settling `row_cancel_answer` where the copy shows the order ended. A lookup that settles nothing journals nothing. The sync at each decision looks up each pending `row_cancel` the same way, so one the switch's release left pending settles once the broker no longer lists the order, if that comes before its deadline. Past its deadline the supervisor halts the session's run at its next tick, before the sync runs, so where the switch was released the page tells a person to pull it again, whose pass looks the id up. A switch still pulled looks it up on its own. In a later session execution's start looks the id up, as [A restart before the data is ready](#a-restart-before-the-data-is-ready) says. The pass journals no `switch_done` while any `row_cancel` is pending, and each row a read still lists is named until the broker stops listing it, apart from one whose refused cancel the next pass sends again within the limit. A pending `row_cancel` pages past the same deadline as a `cancel`, 2 minutes from its own entry or the cancel cutoff of the session its read was made for, in the pass and in the supervisor's halt on an unsettled cancel, and the page after an unclean stop names it among the cancels sent and not settled. An order in doubt whose row was cancelled by its id, and which a lookup then acknowledges, gets no cancel by client order id while that cancel is pending, and one the broker refused counts toward the pull's 3 cancels of the order. Where the broker settled it, the cancel by client order id meets the order ended and journals it `Cancelled`. A `row_cancel` of a row an `unmatched_order` keeps ends no hold, which only the release test's `clear` ends.

##### What happens when the journal cannot be read or take a write

A pull sends no cancel the journal cannot hold, because an outside write with no record cannot be matched afterwards. Where the journal's entries cannot be read, or the store cannot take a write, execution sends no cancel and alarms, and `ithildin switch pull` names the broker's own console, where a person cancels by hand. On shadow, whose simulated broker has no console, it gives the step [`ithildin switch pull`](../what-a-person-runs.md#ithildin-switch-pull---account-a---name-n) names for shadow, which depends on whether the pull's own write landed. Monitoring's second alarm still pages at the deadline of a pull the journal holds, where monitoring can read the journal, as [Rule 10](../design.md#rule-10-the-kill-switch-is-a-blob) says. [Rule 10: the kill switch is a blob](../design.md#rule-10-the-kill-switch-is-a-blob) and the [2026-11-07](../design.md#2026-11-07) entries in design.md hold the rule.

The same holds where the entries read and do not replay, because [every entry is recorded on a view](05-building-blocks.md#nothing-is-stored-that-a-replay-would-refuse) and there is none. Execution sends no cancel and alarms, and a person cancels at the broker's console, or on shadow the reason says no step waits at a broker, as entry 6 of [2026-11-25](../design.md#2026-11-25) says. `test_a_journal_that_does_not_replay_sends_no_cancel_and_names_the_console` in `tests/test_kill_switch.py` holds it for an entry of a kind this release does not know, for bytes that are not an entry, and for a store that refuses the read.

##### What happens when execution is down at the pull

A starting execution instance checks the switch as soon as its digest check passes and its journal check, which replays every entry to the head and takes the older ones from checkpoints it proves, passes. If it finds the switch set, it takes the account's lease and cancels by the steps under [What happens after a pull](#what-happens-after-a-pull). So a switch pulled while execution is down still cancels once the host restarts it.

##### What happens when the switch cannot be read

A switch that cannot be read halts with the reason "kill switch unreadable" and the error, so the journal never mistakes a permission problem for a deliberate pull.

##### Why a pull also cancels market-on-close orders

Market-on-close orders are sent between close−20 and the cutoff, which this doc proposes as close−12, and rest at the broker until the close. So a switch pulled in that window stops nothing already sent unless it also cancels them, which is why it does.

Cancelling an unfilled order sells nothing, so the pull is still a stop and not a flatten.

#### The cancel cutoff

The exchange stops taking cancels of closing-auction orders some minutes before the close, so a switch pulled after that cannot stop the fill, and execution's report of its cancels says so. The cancel cutoff is the earlier of Alpaca's and the exchange's. NYSE Arca, where GLD and USO list, refuses cancels of closing-auction orders from 15:59, as a [Lightspeed guide](https://lightspeed.com/support/lightspeed-trader-on-close-and-on-open-guide) and an [SEC filing](https://www.sec.gov/files/rules/sro/nyse/2018/34-84804.pdf) on its closing freeze describe. Alpaca's [order page](https://docs.alpaca.markets/docs/orders-at-alpaca) names no separate cancel cutoff, so this doc takes close−10, Alpaca's entry cutoff and 15:50 on a full day, as the cancel cutoff until Alpaca says otherwise. That is an assumption that errs early, and [#10](https://github.com/l3a0/ithildin-runtime/issues/10) confirms Alpaca's real one.

### Every alarm and its drill

Every alarm has one row, with the reason it writes and the drill that fires it, in [Halts and drills](../halts-and-drills.md#every-alarm-and-its-drill). The paper gate reads that list.

## The life of an order

A state diagram shows the states one thing can be in and what moves it between
them. Each transition is a journal entry written before the next step. An execution instance taking over a send stage whose runner died writes two of them after the fact, when it finds the gap, as [Who takes over a dead send stage](../design.md#rule-9-fifth-item-who-takes-over-a-dead-send-stage) says: `Abandoned` for an order a crash left without a `sending` entry, and the crash half of `InDoubt`.

The figure below is a C4 code diagram.

```mermaid
stateDiagram-v2
    [*] --> Intended: order manager plans it
    Intended --> Refused: risk gate refuses
    Intended --> Approved: risk gate approves
    Intended --> Abandoned: a check before the gate fails, another writer<br/>takes the number of the verdict entry, the store<br/>does not take it, or a restart
    Intended --> Abandoned: the gate halts on an input,<br/>which halts the decision
    Approved --> Abandoned: a partner is refused, another writer takes the number<br/>of the sending entry, the store does not take it,<br/>its last moment passes, or a restart comes before it
    Approved --> Sending: execution journals the sending entry
    Sending --> Acknowledged: the broker acknowledges it in an answer<br/>read whole, unless it is a late order,<br/>which halts
    Sending --> InDoubt: no answer, a crash, a refusal saying<br/>the broker already holds the id, or an answer this<br/>release cannot read, that was cut short, that differs<br/>from the order or that says two things of it
    InDoubt --> Acknowledged: a lookup by the broker's id finds it, unless it is<br/>a late order under an older lease, disagrees<br/>with its sending entry, shows it rejected with a fill,<br/>or shows it rejected while its list row shows<br/>a fill or a state other than working,<br/>pending a cancel or rejected,<br/>which halts first, or the process<br/>that sent it journals the answer it kept
    InDoubt --> Lost: a whole order list asked for once<br/>its time in force has run out omits it,<br/>and neither the journal nor any stored read<br/>shows the broker had it
    Acknowledged --> PartlyFilled: some shares fill
    PartlyFilled --> Filled: the rest fill
    Acknowledged --> Filled: all shares fill
    Sending --> Abandoned: a check before the broker call fails,<br/>or the adapter proves nothing was sent
    note left of Abandoned
        A failed check on the switch, a run or account halt,
        its own result key, the lease tag, the loss stop, the hard caps
        or the order's last moment also halts.
        A switched-off strategy abandons without halting.
        A close reads the checks as design.md's
        checks before a broker call say.
    end note
    Acknowledged --> Expired: a day or market-on-close order<br/>stays unfilled at the close
    PartlyFilled --> Expired: the rest stay unfilled at the close
    Sending --> Rejected: the broker refuses the submit in an answer<br/>read whole, other than a refusal saying<br/>it already holds the id
    Acknowledged --> Rejected: the broker rejects it after taking it, as sync finds,<br/>or as the lookup of an order in doubt finds<br/>straight after it journals the ack
    Acknowledged --> CancelSent: execution journals the cancel, for a failed pair leg,<br/>and for the kill switch, a later plan or a sort
    PartlyFilled --> CancelSent: execution journals a cancel of the rest,<br/>for the same reasons
    InDoubt --> InDoubt: execution journals the bytes of a later answer<br/>that does not settle it
    InDoubt --> InDoubt: the kill switch's pass journals a cancel by the broker's id<br/>of a row a list returned, and the order stays blocked<br/>and counted until a lookup settles it
    CancelSent --> CancelSent: execution journals an answer that settles nothing,<br/>or a part fill
    CancelSent --> CancelSent: the kill switch journals a new cancel, under the rule<br/>for a cancel whose answer is lost
    CancelSent --> Cancelled: the broker confirms, or a lookup finds it cancelled
    CancelSent --> Filled: the last shares fill, before the cancel landed
    CancelSent --> Expired: it stays unfilled at the close, because the exchange<br/>had stopped taking cancels
    CancelSent --> Acknowledged: execution journals that the broker refused the cancel,<br/>with no fill in the journal
    CancelSent --> Acknowledged: execution journals that a check before<br/>the broker call stopped it, which #35;272 builds
    CancelSent --> PartlyFilled: the same, for an order already part filled
    Refused --> [*]
    Abandoned --> [*]
    Lost --> Lost: execution journals an open order or fill on its id<br/>as unmatched, which halts
    Lost --> [*]
    Filled --> [*]
    Expired --> [*]
    Rejected --> [*]
    Cancelled --> [*]
```

`Refused` is the platform's own risk gate saying no. `Rejected` is the broker
saying no.

`journal/orders.py` holds the moves built so far as one table, and an entry that asks for a move it does not hold halts, naming the entry, the order and its state. It holds every move of `CancelSent` and `Cancelled` but one, the cancel a check stops, which is [#272](https://github.com/l3a0/ithildin-runtime/issues/272)'s. The new cancel under the rule for a cancel whose answer is lost is taken only as the kill switch's repeat, whose cause is a read of the kill switch's stage stored after the order's newest cancel, with an answer to that cancel journaled, and it keeps that cancel's clock. [#273](https://github.com/l3a0/ithildin-runtime/issues/273) builds the resend for every other stage. An answer to a cancel the kill switch has since repeated moves nothing, unless it says the order is cancelled, and an answer to any other earlier cancel folds as it did before the repeat existed. A `row_cancel` of a row of an order in doubt leaves it `InDoubt`, keeps it from ever being given up as `Lost`, and no answer to one moves any order. A refused cancel returns the order to `PartlyFilled` where the journal holds a fill of it, and to `Acknowledged` where it holds none, reading the journal's fills and never the broker's copy. Nothing moves a `Lost` order on, and an open order or a fill on its broker's id is kept as unmatched, because no `ack` mapped the id.

### How an order leaves `InDoubt`

`InDoubt` is the state a crash between sending and the ack lands in. It lets the journal say "the platform does not know whether the broker has this order", rather than leaving the next decision to guess.

The way out is to ask the broker, by the broker's order id, which the broker's order list supplies for an order with no ack. The process that sent the order may also still hold the broker's answer, where the journal did not take it at the time, and journals it when it can. Sending the order again is never a way out.

A lookup that finds the order rejected with nothing filled journals the `ack` and then `rejected`, in one settle, so the order leaves the book and a pair's accepted leg reads as alone and is cancelled. A crash between the two entries leaves the `ack`. The next sync, the sync thread's or recover's, then looks the order up again and journals `rejected` from its own answer, with the same reason. The kill switch's pass can cancel the order first, and then it stays `CancelSent` and halts every session, which [#591](https://github.com/l3a0/ithildin-runtime/issues/591) holds. A lookup that finds the order rejected with a fill keeps it `InDoubt` and halts, and the owner rules on it. So does a lookup that finds it rejected with nothing filled where the list row read just before shows a fill, or a state other than working, pending a cancel or rejected.

A lookup that finds nothing, or a whole order list that does not show the order, keeps it `InDoubt`, counted at its worst case, until its time in force has run out. Only a whole order list asked for after that gives an order up, which then becomes `Lost`. A closing-auction order's time runs out at its session's close plus twice the clock's bound. An order for the day's runs out at midnight in New York at the end of its own session's day, so it is given up the next morning. A list never gives up an order the broker once showed, as [An order the broker once showed is never given up](#an-order-the-broker-once-showed-is-never-given-up) says. A lookup that finds nothing keeps it in doubt and halts at any time. It stays because a request sent just before a crash can still arrive after that read.

Execution's start, recover, the kill switch's pass, the takeover of a dead runner's send stage and the release of a contract-suite run each settle orders in doubt, so each can give one up. The order path sends the alarm itself, from the process whose `lost` entry the journal took, so a caller that finds the order already given up sends none. Where the store stops answering at that entry, the alarm says the order may be lost, because the entry may stand. Where it does not, a later settle gives the order up and alarms again. A release runs in a person's terminal, so its alarm prints there and reaches no phone. The price is that a process that dies between the entry and the alarm never sends it. The next session's start still holds every strategy where the order halted its run.

#### An order the broker once showed is never given up

`Lost` means the platform stopped waiting, and the next decision plans as if the order had never been sent. An order the broker had may still rest or fill, so giving it up can leave the account holding more than its caps allow. A whole list that omits an order is evidence that the broker never had it only while nothing else the broker said shows otherwise.

A read can show the order and settle nothing. The lookup by the broker's id can fail after the list showed the row. The kill switch's pass can list the row and stop before it cancels it. A second capture can halt because the account moved. None of these leaves an entry that names the order. Each leaves its file, and the journal names the file.

The broker's answer to the submit itself can show it too. The journal keeps that answer's bytes in the order's `in_doubt` entry, beside the reason the answer settled nothing. Any answer may mean the broker has the order, such as a success nobody can read, a refusal of a repeated id or a copy whose quantity differs. The one exception is an answer the adapter calls `unknown`, such as a rate limit or a 5xx error page, which says nothing of the order. One longer than the entry keeps counts all the same, since its end is gone.

So before execution gives an order up, it takes these steps.

1. It checks the journal for a list that held the order. A `row_cancel` that names the order, or an `unmatched_order` whose row carries its client order id, shows one.
2. It checks each `in_doubt` entry of the order that holds an answer. The entry keeps the order in doubt unless its reason is that the answer is `unknown`. An older release wrote that reason for more answers, so bytes that hold the order's client order id, or the words `client_order_id`, keep it in doubt under any reason. An older entry whose bytes hold neither, such as an empty success, still lets the order go.
3. It takes the file each `read` entry names, and the list each `takeover` entry names, for every such entry after the order's `sending`. An earlier read cannot show an order nobody had sent.
4. It reads each file back and checks it against the SHA-256 the journal names. A file that does not show the order is read back once in a process.
5. It looks for the order's client order id anywhere in the broker's answer, which covers rows and pages, and a fill where the fill carries that id. A lookup of the order itself also shows it by any row it found, or by an answer to the broker's id.

**Table:** What each stored read does to an order a whole list omits

| The stored read | What follows |
| --- | --- |
| It does not show the order | Execution goes on to the next read, and gives the order up once none is left |
| It shows the order | The order stays `InDoubt`, and the halt names the file. A send stage looks again, as after any lookup that settles nothing |
| It is missing, or its bytes differ | The order stays `InDoubt`, and the halt names the file and what is wrong with it. Execution's start pages it as a fault. [Putting a missing file back](../what-a-person-runs.md#put-a-stored-read-of-the-broker-back) lets the next lookup judge it, and the owner rules on the order of an altered one |
| Its bytes are the ones the journal names, and they hold no read of the broker, or a page that is not UTF-8 | The same, except that no copy of the file ends the halt, so the owner rules on the order |
| The store does not answer | The order stays `InDoubt`, and the outage pages |

A later lookup that finds the order still journals its `ack`, so an order kept in doubt this way can still settle. Until then the account stays halted and the owner rules on it. An answer to the submit can keep an order in doubt that the broker never had, such as a refusal nobody can read, or a plain refusal that came after another instance had already journaled the order in doubt. Such an order keeps the account halted until the owner can settle it, and [#605](https://github.com/l3a0/ithildin-runtime/issues/605) holds the command for that. The price is worth paying because a wrong `Lost` can double a position.

The fold refuses a `lost` on the first step's evidence alone. It reads no file, and a journal that already holds a `lost` against the submit's answer still replays.

Two reads that nothing judged are named only for this check, under the stage name `execution/unjudged`, which is no stage of the table. One is a takeover's list that did not come whole. The other is the later capture of a second attempt, where the account may have moved between the two or an order is in doubt. While an order is in doubt, that capture is named before the first one is read back, because a first capture another release wrote halts the stage there.

The check sees only what is stored and named, so what the broker said counts for nothing in seven cases.

1. The file was stored and no entry names it. The process stopped before it journaled the `read`, the journal did not take the entry, or the stage halted first, as when the alarm for a second capture cannot be sent. [#894](https://github.com/l3a0/ithildin-runtime/issues/894) holds this case.
2. The store did not take the file.
3. The read raised, so it gave nothing to store. Alpaca's adapter raises on a list, other than the list of open orders, that holds any row it cannot read. A stage that reads the whole account makes five calls and stores them as one file, so one call that raises loses the others' answers too.
4. The sync thread stopped the pass before it stored the read. It stores one only where it would journal something.
5. A run of the contract suite read the list only to time or count it.
6. The answer to the submit never reached the journal. The process stopped before its `in_doubt` entry, or the answer did not come whole, because the connection broke, the call's deadline passed or the answer passed 4 MiB. The adapter raises then, and the entry holds no bytes. [#894](https://github.com/l3a0/ithildin-runtime/issues/894) holds this case too.
7. The read holds a fill that names only the broker's own id for the order, as Alpaca's fills do. The next recover halts on such a fill as unmatched, whether the order was given up or not.

An order in doubt across a release that changes the shape of a stored read stays in doubt unless `execution/shown.py` still reads the old shape, so such a release keeps the old one there.

The price is one read of the store for each broker read since the order was sent. Execution pays it only when it is about to give an order up. The busiest session on shadow held 57 such reads on 2026-12-26, a few seconds of reading. A kill switch left pulled beside an order in doubt adds two at each pass, so a whole session of passes adds thousands, which take minutes. That is why the pass gives an order up only after its cancels, as [What is built of the pull](#what-is-built-of-the-pull) says.

### What the next decision does with `Abandoned` and `Lost`

**Table:** The two end states the order manager plans around

| State | What it means | What the next decision's order manager does |
| --- | --- | --- |
| `Abandoned` | The order never reached the broker | Plans from the book as if the order had never existed |
| `Lost` | The platform stopped waiting, and sending is unproved | Plans from the book the same way |

### What halts as unmatched

An open order or a fill on an order the journal holds as `Lost` or `Abandoned` is journaled as received as unmatched and halts, as `test_a_fill_on_an_order_given_up_as_lost_is_kept_as_unmatched_and_halts` holds for a `Lost` one. A late order under an older lease halts too, named as late, at the sync's read of the broker: its stored read is journaled and no unmatched entry is, as `test_4_the_brokers_read_that_lists_a_late_order_halts_naming_it` holds.

### What becomes of an order after its cancel

**Table:** What happens to an order after each way its cancel can end

| How the cancel ends | The entry | What happens to the order |
| --- | --- | --- |
| The broker's copy says cancelled, with the journal's fills | `cancelled` | It is `Cancelled` |
| The broker's copy says expired, with the journal's fills | `expired` | It is `Expired` |
| The broker's copy says cancelled or expired with other fills than the journal's | `cancel_answer` | It stays `CancelSent` until the fills arrive |
| The broker's copy says filled, so it filled before the cancel | `cancel_answer`, saying so | It stays `CancelSent`, and its fills arrive through the sync and end it `Filled` |
| The broker takes the cancel with no copy, or with a copy that says working or pending a cancel | `cancel_answer`, a cancel pending | It stays `CancelSent`, still counted at its worst case |
| The broker refuses it, with a copy that says working, before or past the close | `cancel_refused` | It returns to `Acknowledged` or `PartlyFilled`, by the journal's own fills, still counted |
| The answer is lost, is not plain bytes at a UTC time, or is cut past the journal's limit | `cancel_answer`, then one lookup by the broker's order id | It stays `CancelSent` until the lookup settles it, and only the kill switch's pass sends the cancel again, as [Rule 10](../design.md#rule-10-the-kill-switch-is-a-blob) says |
| The lease's renewal failed, so the cancel was not sent | `cancel_answer`, saying it was not sent | It stays `CancelSent`, and the decision halts |
| No such order, a refusal with no copy, a copy of another order, or a copy that says rejected or in no known state | `cancel_answer` with the broker's bytes | It stays `CancelSent`, and the decision halts naming the broker's order id |
| A lookup the broker refuses, with a copy that says working | `cancel_answer` with the broker's bytes | It stays `CancelSent`, and the decision halts, since a refused lookup says nothing of whether the cancel was refused |
| A check stops the cancel before the broker call, which [#272](https://github.com/l3a0/ithildin-runtime/issues/272) builds | Execution journals that | It returns to the state it was in, still counted |

The order path's cancel, its lookup and the sync all judge an answer by this one table, which `cancel_entry` in `execution/order_path.py` holds. A lookup is judged the same way, apart from a refused lookup with a working copy, which halts rather than returning the order, and the sync looks up a `CancelSent` order the broker no longer lists through the same lookup, which stores what it read before it judges it. For a cancel whose answer is lost, [Faults are expected](../design.md#faults-are-expected-and-the-platform-checks-itself-while-it-runs) says when it is sent again and when it halts. Only the kill switch's pass resends a cancel, and [#273](https://github.com/l3a0/ithildin-runtime/issues/273) builds the resend for every other stage, and a cancel still unsettled past its deadline halts the run. For a plan's cancel, the next recover stage settles what it can by lookup.

### How an order reaches `Cancelled`

`Cancelled` is reached four ways.

1. Through the kill switch.
2. When one leg of a pair is accepted and the other fails.
3. When a later decision's plan no longer wants an unfilled order or replaces it, as design.md's `### Strategies, schedules and decisions` says.
4. Through a sort, under a strategy's off switch or a halt that cancels this way, as [How a sort runs](../halts-and-drills.md#how-a-sort-runs) says.

A replacement is a new order with a stamp of its own, sent only once the old order's cancel is confirmed. Each way the cancel is journaled first, and the sync then counts it as the platform's own. The second way is built, and so is the first for every order the journal holds acknowledged, by [#237](https://github.com/l3a0/ithildin-runtime/issues/237). The kill switch's cancel by the broker's id of a row the journal does not hold, holds ended or holds in doubt is built too, by [#305](https://github.com/l3a0/ithildin-runtime/issues/305), and its repeat of a refused or lost cancel by [#310](https://github.com/l3a0/ithildin-runtime/issues/310). A sort is [#306](https://github.com/l3a0/ithildin-runtime/issues/306)'s, and a plan's own cancel is [#272](https://github.com/l3a0/ithildin-runtime/issues/272)'s. The sync halts on a `cancelled` copy of an order the journal holds no `cancel` entry for, as the broker's own cancel.

## The life of a run

One decision's chain moves through these states. In shadow, paper and live a
run is one trading day's decisions. In a backtest it is every decision of the
span. A halt ends only its own decision's chain.

The figure below is a C4 code diagram.

```mermaid
stateDiagram-v2
    [*] --> Starting
    Starting --> Halted: the kill switch is set, or a worker on another release<br/>halts with "release changed"
    Starting --> Preparing: workers wait on the decision's inputs
    Preparing --> Halted: on any cause the note beside Preparing lists
    note left of Preparing
        Preparing halts when it finds
        data missing, stale or not ready,
        a price that contradicts itself,
        a price of unstated kind,
        a quote that fails its check,
        a lookback that crosses a change of series,
        a journal that does not replay,
        a fill in dispute that no clear released,
        an unknown stamped fill,
        an unstamped order,
        a fill with no stamp,
        an order the broker placed itself,
        or book and broker that disagree.
    end note
    Preparing --> Deciding: data writes the snapshot, execution reconciles the book
    Deciding --> Halted: a worker halts
    Deciding --> Sending: portfolio construction writes the target portfolio
    Sending --> Halted: on any cause the note beside Sending lists
    note right of Sending
        Sending halts when
        the risk gate refuses or halts on an input,
        the day's loss is past the stop,
        the kill switch is set,
        the run or account halts,
        the lease is lost,
        an order's last moment passes,
        clocks disagree,
        a loss cannot be computed with positions held,
        an order is in doubt,
        or a restart comes mid-send.
    end note
    Sending --> Reporting: the journal holds every order and its answer
    Halted --> Reporting: a halt lands as a result, then monitoring<br/>journals it and raises the alarm
    Reporting --> Done: monitoring pages what it found<br/>and pings the heartbeat
    Done --> [*]
    Starting --> Failed: a worker's heartbeat stops,<br/>or none of its instances is healthy
    Preparing --> Failed: a worker misses its deadline, its heartbeat stops,<br/>or none of its instances is healthy
    Deciding --> Failed: a worker misses its deadline, its heartbeat stops,<br/>or none of its instances is healthy
    Sending --> Failed: a worker misses its deadline, its heartbeat stops,<br/>or none of its instances is healthy
    Failed --> Reporting: the run's halt reaches every worker as an event
```

### What `Preparing` does

`Preparing` is the first phase of a decision, in two steps.

1. Data reads the snapshot.
2. Once that snapshot, its own send result for the decision before and its read after that decision's close exist, execution settles orders in doubt, journals fills, writes the book and reconciles it with the broker.

A report of each decision, which would reconcile again, is [#11](https://github.com/l3a0/ithildin-runtime/issues/11)'s and deferred.

### Where the run's state is kept

The supervisor holds none of these states in memory. It reads them from storage: which components have a decision result, and whether a result is a halt.

- A restarted supervisor finds the state the same way, while the workers keep running.
- A worker the host restarts checks its own result key for each decision, reads the blobs that exist, and writes the ones that are missing.

### How a halt differs from a failure

A halt and a failure differ in what they stop.

- A halt stops one decision, and in every mode the run goes on to the next decision. A later decision halts too while the account's halts folder holds a halt whose cause holds the account and that no clear has released: on live every cause that writes a hold, and on shadow and paper the causes the account's hard caps name, as [Rule 7: a halt is final for its decision](../design.md#rule-7-a-halt-is-final-for-its-decision) says.
- A failure stops the whole run.

Both pass through `Reporting`, so a halted or failed decision still reaches monitoring and its journal entry, and monitoring sends the alarm, without its reason, to the environment's push topic, which delivers each one. If monitoring itself is what failed, no ping arrives, and the dead-man check raises the alarm.

### Who clears a halt

A halt is final for its decision, which is this doc's choice. The owner or the operator clears it, and only the owner clears a live account's halt. Clearing never reruns the decision. The next decision starts fresh, and it halts again while the kill switch is set, the cause is still there, or the account's halts folder holds a halt whose cause holds the account and that no clear has released. On live every cause holds the account until the owner clears it, and today only the causes that write a hold carry that out, as [Rule 7: a halt is final for its decision](../design.md#rule-7-a-halt-is-final-for-its-decision) says. On shadow and paper only the causes the account's hard caps name do, which are an order the platform did not send, a snapshot that cannot be stored or confirmed, and the two halts [A fill is measured from the decision](../design.md#a-fill-is-measured-from-the-decision-and-a-position-depends-on-a-market-it-does-not-control) keeps until a person clears them, a price of unstated kind and a quote that fails its age and status check, which [#309](https://github.com/l3a0/ithildin-runtime/issues/309) built. So on shadow and paper a bar the contradiction rule flags, or a lookback that crosses a change of series, halts its own decision and holds nothing itself. The day's loss that halt leaves unread holds an account that has sent an order under `loss_unread` until a person clears it, wherever the caps hold that cause, as [When the stop is tested](#when-the-stop-is-tested) says. A quote that was good when the gate judged it is the exception to the age check's hold: one that reaches its maximum after the gate and before the broker call, or that would not last its plan's sends, halts only its own decision there too, as entry 12 of 2026-11-26 in [Decisions](../design.md#decisions) rules. A halt for a book that disagrees with the broker also stays open there until a person clears it. Where that rule lives is a proposal for [#11](https://github.com/l3a0/ithildin-runtime/issues/11).

### When the run stops

The run's stop waits for four things, as design.md's [Who stores the stop, and when](../design.md#who-stores-the-stop-and-when) says.

1. Every decision has a result.
2. In shadow, paper and live, every blob a stored halt of the run names is stored, such as a fired loss stop's blob that S3 refused while the process holding it lives. An execution instance that waited on another's claim on a send, and whose read of the day's loss halted while it held a blob S3 has not stored, such as that firing's, stores a halt of its own beside the send result for this, which the supervisor reads once nothing else keeps the stop out, and at a stall, so the stall's alarm names its blobs. The latch tries `stop.json` on every exit that still holds a firing the journal never took, so the halt that comes with such a firing names it wherever S3 has not stored it. A halt the receive loop drops no longer keeps the stop waiting for its blobs, and its `HALT_DROPPED` alarm's reason names them, with the kill-switch step for `stop.json`, as [Who stores the stop, and when](../design.md#who-stores-the-stop-and-when) says.
3. Monitoring has recorded each of the plan's ping-only entries.
4. In shadow, paper and live, the run's end has passed, the later of the market's close and the plan's last ping-only entry, and execution's read after the close, monitoring's daily report and its comparison with a replay of the same day each have a result at the session's last decision, a halted one included, as [When the read after the close goes wrong](#when-the-read-after-the-close-goes-wrong) says. The outcome match has also run at or after thirty minutes past the close, and the retiring check has judged the session of each strategy with a sample, as [The outcome match and the retiring check](#the-outcome-match-and-the-retiring-check) says.

So execution serves a pull of the kill switch until the last moment a cancel could land, and the closing auction's fills are reconciled the same evening.

The read after the close runs in six steps, in the stage `execution/close`. The same steps appear, grouped as four, under [After the close](#after-the-close).

1. Execution reads the day's fills and the broker's positions, open orders, cash and records.
2. It sorts nothing until the sort of [#306](https://github.com/l3a0/ithildin-runtime/issues/306) is built, which is deferred until the Live step.
3. It journals the fills and each record as an outside entry.
4. It reconciles, then reads the account's settings and judges them as recover does, and a difference pages and holds nothing.
5. It stores a result naming each order the session's decisions and closes planned as settled or still open.
6. Monitoring's daily report reads that result, and the supervisor waits for it and for the comparison with a replay of the same day before it stores the stop, as it waits for every stage's.

In shadow the read finds the market-on-close order open, which counts as read, because the simulator fills one only once a decision's prices hold the session's close.

The host's timer stops every unit after that stop.

### When the read after the close goes wrong

Three cases go wrong, and the stage `execution/close` handles each.

**Table:** What happens when the read after the close goes wrong

| What goes wrong | What happens |
| --- | --- |
| The read fails, such as a broker that does not answer or a read that does not come whole | The stage halts and pages the owner once in a process through `execution.close-read`. The supervisor stores the stop as after any halted stage, unless the halt names a blob storage does not hold, and the next recover stage, where execution settles orders and journals fills before a decision, reads the same fills and reconciles before any order |
| The read misses a written time | The supervisor's stall alarm pages an hour after the close, naming the stage and its decision, and the start ends with no stop, as [The life of a run](#the-life-of-a-run) says |
| The read finds a difference | The same as a read that fails. It holds nothing there, as the owner ruled on 2026-12-01, because the next recover reads the same fills before any order and holds the account where the difference still stands |
