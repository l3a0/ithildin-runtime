# Architecture, section 8: Crosscutting concepts

This page is section 8 of [the architecture](00-README.md), in the order of the arc42 template. It answers what is stored, where, and in which format, for every component.

## Contents

- [What is stored](#what-is-stored)
  - [Where each entity is kept](#where-each-entity-is-kept)
  - [How recorded blobs are checked](#how-recorded-blobs-are-checked)
  - [File formats and keys](#file-formats-and-keys)

## What is stored

An entity-relationship diagram shows what is kept and how the records point at
each other. A pair of bars at a line's end means exactly one, and a circle with a
crow's foot means zero or more.

The figure below is a C4 code diagram.

```mermaid
erDiagram
    VINTAGE ||--o{ BAR : "holds"
    INSTRUMENT ||--o{ BAR : "is priced by"
    RUN ||--o{ SNAPSHOT : "acts on, one per decision"
    RUN ||--o{ ACCOUNT_FILE : "captures, one per decision"
    SNAPSHOT }o--o{ BAR : "lists"
    RUN ||--o{ JOURNAL_ENTRY : "writes"
    JOURNAL_ENTRY }o--o| ORDER : "records a step of"
    ORDER ||--o{ FILL : "fills by"
    RUN ||--o{ REPORT : "reports each session"
    RUN ||--o{ SIGNAL : "records"
    RUN ||--o{ DECISION_RESULT : "ends each stage's decision with"
    DECISION_RESULT ||--o{ OUTPUT_FILE : "lists"
    RUN ||--|| PLAN : "lists its decisions in"
    RUN ||--o{ HEARTBEAT : "is watched through"
    RUN ||--o{ RESTART_RECORD : "records each restart in"
    JOURNAL_ENTRY |o--o| OVERRIDE : "names by SHA-256"
    JOURNAL_ENTRY |o--o| RELEASE_BLOB : "names by SHA-256"
    JOURNAL_ENTRY }o--o| HALT_FILE : "names by its id"
    LEASE }o--|| RUN : "is held by a process of"

    SNAPSHOT {
        string key
        string sha256
        datetime decision_at
        bool provisional
        string segments "key, S3 version and SHA-256 of each"
        string partitions "each sealed quotes partition's vintage_id"
        string bars "each with its vintage_id"
        string quotes "every Quote field"
        string rows "every other row the cut kept, as text"
        string faults "each reason the read failed"
        string quotes_read_at "the worker's clock, or null"
        string clock "the reading the decision was judged by"
        string ledgers "each ledger's SHA-256"
    }
    ACCOUNT_FILE {
        string key
        string sha256
        string positions
        string open_orders
        decimal cash
        datetime since
        string fills
    }
    VINTAGE {
        string id
        string origin
        string vendor
        string symbol
        string basis
        date first
        date last
        date downloaded
        string sha256
    }
    BAR {
        string instrument
        date session
        datetime end
        string interval
        decimal close
        datetime first_seen
    }
    RUN {
        string id
        string deployment
        datetime first_decision
        datetime last_decision
        string mode
        string release
        string outcome
    }
    SIGNAL {
        string run_id
        datetime decision_at
        string strategy
        string name
        decimal value
        date first_session
        date last_session
        string release
    }
    DECISION_RESULT {
        string key
        string sha256
        string stage
        datetime decision_at
        string kind
        string halt_reason
        string halt_cause
        string inputs
        string release
        string config_hashes
        datetime stored_at
    }
    OUTPUT_FILE {
        string key
        string sha256
        string stage
        datetime decision_at
        string name
        string inputs
        string release
        string config_hashes
        datetime stored_at
    }
    JOURNAL_ENTRY {
        int seq
        int format
        datetime built_at
        string prev_hash
        string body "holds kind, writer and the kind's fields"
        string kind "read from body"
        string client_order_id "read from body"
        datetime stored_at "S3's metadata"
    }
    ORDER {
        string client_order_id
        string strategy
        string instrument
        decimal qty
        string state
    }
    FILL {
        string fill_id
        string correction_id
        string broker_order_id
        string client_order_id
        string instrument
        decimal qty
        decimal price
        string at_text
        datetime at
        datetime received_at
        string excess_places
        string basis
    }
    PLAN {
        int format
        string deployment
        string run
        string mode
        string release
        string decisions
    }
    HEARTBEAT {
        int format
        string writer
        datetime at
    }
    RESTART_RECORD {
        int format
        string worker
        int restart_count
        int exit_status
        string signal
        string error_tail
    }
    LEASE {
        int format
        string key
        string holder "VM, boot, container, restart count and handler"
        string release
        string run
        string etag
        datetime taken
        datetime expires
        string status "only on a plan's lease"
    }
    OVERRIDE {
        string key
        string sha256
        string account
        string changes
        string evidence
        string built_against
    }
    RELEASE_BLOB {
        string key
        string sha256
        string account
        string halt_id
    }
    HALT_FILE {
        string key
        string account
        string component
        string cause
        string reason
    }
```

### Where each entity is kept

The entities live in eight stores, one of them kept by marketlake, and each keeps its own rule. Five of them are the cylinders in both diagrams under [Data flow](06-runtime.md#data-flow), by the same names.

1. [marketlake](#marketlake-holds-vintage-and-bar) holds `VINTAGE` and `BAR`.
2. [Run records](#run-records) hold `SNAPSHOT`, `ACCOUNT_FILE`, `SIGNAL`, `DECISION_RESULT` and `OUTPUT_FILE`.
3. [The security master](#the-security-master) holds `INSTRUMENT`.
4. [The journal](#the-journal) holds `JOURNAL_ENTRY`.
5. [Daily reports](#daily-reports) hold `RUN` and `REPORT`, and beside them each session's comparison with a replay of the same day, on shadow and on paper. Paper's promotion reads shadow's.
6. [The simulated broker's account](#the-simulated-brokers-account) holds the simulator's orders and positions.
7. [Account controls](#account-controls), the account's own blobs, hold `LEASE`, `OVERRIDE`, `RELEASE_BLOB`, `HALT_FILE`, the kill switch, the strategies' off switches, a fired loss stop and the hard caps.
8. [Split records and saved broker statements](#split-records-and-saved-broker-statements) are recorded facts. Split records are a tracked file, and the place for saved broker statements is not yet written.

#### marketlake holds `VINTAGE` and `BAR`

Every bar, captured or imported, lives there, with its source and checksum in marketlake's manifest.

A repair can overwrite a partition, whose old copy marketlake's bucket versioning keeps, so [#16](https://github.com/l3a0/ithildin-runtime/issues/16) says lake partitions are not vintages. A bar's `vintage_id` is therefore its partition's path and S3 version id, which together name one copy, and a re-read fetches by that version.

marketlake's lake is private and backed up off the machine, which is what the premise asks of captured bars, and it keeps them out of this public repository. The checksums this repository commits are the partition checksums a snapshot records, for any run a test or a report pins.

Imported history from quantitative-trading arrives with that repository's own checksums, from its [`data/vintages.jsonl`](https://github.com/l3a0/quantitative-trading/blob/19aadbeb9730bf34f724af5688669b6bc208d136/data/vintages.jsonl), so the import can prove it read the recorded bytes. [l3a0/marketlake#938](https://github.com/l3a0/marketlake/issues/938) built the import. Yahoo's two files of GLD and USO are in no repository. marketlake's import accepts each of them only at the SHA-256 that [l3a0/marketlake#1025](https://github.com/l3a0/marketlake/issues/1025) pins, and the files, kept off the lake, stay the record. Yahoo's two files of SPY and QQQ are held the same way, each at the SHA-256 that [l3a0/marketlake#1043](https://github.com/l3a0/marketlake/issues/1043) pins.

#### Run records

Run records serve two purposes. They are how the workers pass work to each other, since each stage's output is the next stage's input, and they are the record of what each decision saw and did.

Run records hold `SNAPSHOT`, `ACCOUNT_FILE`, `SIGNAL`, `DECISION_RESULT` and `OUTPUT_FILE`, as blobs in S3 under the run's prefix, each written once at a key fixed by the run, the stage, the decision and, for an output file, its name.

- A snapshot lists the marketlake bars one decision read, by partition, each with its checksum in the bar's `vintage_id`. A read before sealing is marked provisional, and the snapshot then names each segment opened with its checksum. A read of the sealed day names each quotes partition by its `vintage_id` instead. Either holds every `Quote` field, every other row the cut kept and each reason the read failed.
- A signal record holds a value the alpha model fitted, such as the hedge ratio or the z-score, with the first and last session whose prices it read. A strategy's signals for one decision are the entries of one file, `signals.json`, beside `forecast.json`. The file's header names the snapshot by its key and SHA-256, and the snapshot's bars name their vintage, so each value says which window of which vintage it was fitted on. A signal of a decision before the close also reads one price of each leg that is no bar's, the midpoint of the leg's quote, whose bid and ask the snapshot holds as received, beside every segment it opened.
- Each blob's header names the blobs it came from, and a halt says why a decision stopped.

**Table:** Which blobs can be regenerated

| Blobs | Can they be regenerated? |
| --- | --- |
| A deterministic component's blobs | Yes, from marketlake, the journal, the hard caps as recover stored them, and the code |
| Data's snapshots, execution's account files, the hard caps as recover read them, the send stage's broker reads, a takeover's broker order list and the order list that maps an order in doubt | No. They capture what was true at the moment, so all are recorded data |
| The restart records the host's stop handler writes | No, but they are diagnostics rather than recorded data. They are kept as long as the operator sets, as design.md's `### Data has a cost, except the data that cannot be recaptured` says. The price is that a record not yet uploaded when its VM is lost is lost with it |
| A backtest's blobs | Yes. They sit in a memory-backed folder and vanish when it ends, because a backtest can be regenerated |

The blobs also make a question such as "how did the backtest's z-score on a decision differ from the shadow run's" a lookup rather than a recomputation.

#### The security master

The security master holds `INSTRUMENT`. It is a small committed file, `src/ithildinruntime/data/security_master.csv`, that changes only through a pull request. The file ships in the release image, so the digest records the mapping. Each row holds the runtime's id, marketlake's ticker, and the first and last session the mapping holds. Rows only add, an id is never reused or removed, and a rename or a delisting is a new dated row, so a backtest's universe keeps the members that later failed. `tests/test_data_files.py` pins every row by hand, because CI's checkout holds no history to compare with. A decision that reads an instrument on a session no row covers halts. The price is that a renamed ticker needs a release. A [strategy bundle](../design.md#where-a-strategy-comes-from) may add rows for an instrument the file does not hold, and can change none of the file's.

#### The journal

The journal holds `JOURNAL_ENTRY`. It is the one numbered log of what the platform did: one per broker account, outside every run, because the book is replayed from it across runs.

Each entry is a blob at a key fixed by the account and its sequence number, and an account's first entry is number 1. It holds these, so the entry itself is the record.

- Its number.
- The time it was built, to the microsecond.
- Its body.
- The hash of the entry before it.

Its own hash is the SHA-256 of those bytes, as [File formats and keys](#file-formats-and-keys) says. `Journal`, in the `journal` package, writes through `BlobStore` for the account the broker adapter names. `ORDER` and `FILL` are read from journal entries rather than kept as records of their own. Each entry is stored before the step it records happens.

Six writers can append.

1. The `ithildin` tool.
2. The supervisor, when it clears a lease or takes one over, when it journals as lost a capture whose worker's process died holding it, as [A write S3 refuses or does not answer](../design.md#rule-1-a-write-s3-refuses-or-does-not-answer) says, and when it journals a stop that left no clean-shutdown record as a `pause`.
3. Monitoring.
4. Execution.
5. On live, before a VM image is rolled back, the VM change credential, for the journal entry of its own kill switch pull.
6. In a live drill the owner approved, the approved drill role, for the journal entries of its own kill switch pull and its own clear.

Only execution, monitoring, the supervisor and the `ithildin` tool may import the `journal` package, so live's VM change credential and the approved drill role may write their entries only by running one of them. [#810](https://github.com/l3a0/ithildin-runtime/issues/810) settles which for the first and [#11](https://github.com/l3a0/ithildin-runtime/issues/11) for the second, and how the drill's pull carries its run id and its clear stays bound to the tag of its own pull, as [Rule 10](../design.md#rule-10-the-kill-switch-is-a-blob) requires.

`Journal.record` is the one way any of them adds an entry, as [Nothing is stored that a replay would refuse](05-building-blocks.md#nothing-is-stored-that-a-replay-would-refuse) says. S3's refusal of an existing key is what keeps two of them from taking one number. `record` halts, storing nothing, on an entry the fold refuses or one that does not chain to the stored entry before it, and it never renumbers an entry. Where the key holds the same bytes, the append is the writer's own earlier attempt and is done, and where it holds other bytes, `record` raises `NumberTaken`. That refusal is two writers racing for a number, so it raises none of the alarms on a create-only write whose stored bytes differ. The writer that is refused then views the journal again, decides its step again, and takes the next number. An order's `intent` starts over, its `verdict` or `sending` that lost its number ends the order `abandoned`, and the entry after a broker's answer is appended until it lands, as [Send, once per order](06-runtime.md#send-once-per-order) says.

Who may write which kind is held by two things, and neither is the bucket's grant, which admits a key under `journal/<account>/` whatever the body says. Only `record` adds an entry in this code, and `tests/test_order_sweep.py` shows, in the spellings its tests plant, that only the order path names six of the kinds an order moves by: `intent`, `verdict`, `sending`, `ack`, `in_doubt` and `abandoned`. A `rejected` and an `expired` are recorded by the reads of the broker in recover, the send stage and the read after the close too, through `Account.record`, which takes no kind of the path's own but `rejected`, and a fill by those reads alone. The send stage records its `decision` entry through it as well. [What a journal entry's body holds](#what-a-journal-entrys-body-holds-and-how-a-retry-is-recognised) names each kind's writer. [#11](https://github.com/l3a0/ithildin-runtime/issues/11) holds the question of what a prefix grant cannot limit.

Changing an entry would break the link from the entry after it. Beside that link, the bucket does three things, and [#11](https://github.com/l3a0/ithildin-runtime/issues/11) adds a fourth, so an edit cannot hide.

1. It refuses any replacement or delete by every principal, the owner's included.
2. It keeps every version.
3. It is to lock each entry with S3 Object Lock, which [#11](https://github.com/l3a0/ithildin-runtime/issues/11) builds. No write sets a retention date yet.
4. It alarms on a delete event.

Before live, the live journal, every override, every release, every halt and every recorded capture are replicated to a bucket in a second AWS account, as [The replica before live](../design.md#rule-1-the-replica-before-live) says.

#### Daily reports

Daily reports hold `RUN` and `REPORT`. A `REPORT` is the daily report monitoring's stage `monitoring/report` writes once a session, at its last decision, under `runs/<deployment>/<run>/<decision>/monitoring/report/`. A report of each decision is [#11](https://github.com/l3a0/ithildin-runtime/issues/11)'s and deferred. A report is computed from what the read after the close stored, the account's journal and the inputs the session's stages stored, so losing one costs nothing but the peak and the journal entry it carries to the next report, which that report rebuilds from the account's opening. The run writes it to S3 for the owner to read, not as a record.

A comparison with a replay of the same day is the file `replay.json` that monitoring's stage `monitoring/replay` writes once a session, at its last decision, under `runs/<deployment>/<run>/<decision>/monitoring/replay/`, on shadow and on paper. Paper's promotion job reads shadow's, through the run's `plan.json`, which names that decision, and uses it only where the stage's result at that decision lists it by its SHA-256, so a file a halted attempt left counts for nothing. It is computed from the results the run stored, so losing one of a finished session of shadow's holds that session's digest from paper. Losing one of paper's makes monitoring page at the next session's first decision, and that session never reads as a match.

On paper the stage also writes `emitted.json` beside it, with the orders each decision's replay gave, each halt it stored, the hash each strategy's configuration was read under and the bytes of the caps blob. [The replay of a later release](06-runtime.md#a-new-release-over-an-open-sample-on-paper) compares an open sample's orders with it. Losing one leaves that session with no recorded orders, so no release can settle the sample's replay.

#### The simulated broker's account

A simulated account is a log of calls. Each call that changed the account stores one blob before it returns, outside every run, and a read that changed nothing stores none. The calls are numbered, and they are not an event log of the platform's, which [Processes and files](../design.md#processes-and-files) rules out beside the journal. They stand where a broker's own records stand: only the simulated broker's adapter reads them, and no book is replayed from them.

##### What a blob holds

Every process that writes a log draws a name afresh as it starts, 32 hex characters, which is the blob's `writer`. Two processes' calls therefore never have the same bytes.

The figure below is a C4 code diagram.

```mermaid
classDiagram
    direction LR

    class SimCall {
        +int format
        +str account
        +int call
        +str or None writer
        +datetime or None at
        +datetime or None clock
        +SimEvents events
        +SimState after
    }
    class SimEvents {
        +SimEdit[] edits
        +SimOrder[] placed
        +str[] missed
        +SimOrder[] delayed
        +SimClose[] closed
    }
    class SimState {
        +Decimal cash
        +Map~InstrumentId, Decimal~ positions
        +SimOrder[] open_orders
        +SimOrder[] delayed
    }
    class SimOrder {
        +str or None id
        +str or None client_order_id
        +InstrumentId instrument
        +Decimal qty
        +Decimal filled
        +OrderType type
        +TimeInForce time_in_force
        +BrokerState state
        +datetime submitted_at
        +date session
        +bool read_close
    }
    class SimClose {
        +str id
        +BrokerState state
        +datetime at
        +Fill or None fill
        +BlobRef or None priced_from
    }
    class SimEdit {
        +int count
        +Decimal or None cash
        +InstrumentId or None instrument
        +Decimal or None shares
        +SimOrder or None order
    }
    SimCall o-- SimEvents
    SimCall o-- SimState
    SimEvents o-- SimEdit
    SimEvents o-- SimOrder
    SimEvents o-- SimClose
    SimEdit o-- SimOrder
    SimState o-- SimOrder
```

1. `events` is what the call did: what a fault had someone do by hand, the orders the account took, the ones that arrived too late to take, the ones now on their way, and each order that ended. `priced_from` names the stored snapshot that gave a fill its price.
2. `at` is the account's time, which never goes back, and `clock` the clock's own reading. They differ only on a cancel whose clock read earlier than the account's time, or no UTC time.
3. `after` is the account then. It holds no order that ended before, because a blob that carried every order would cost the square of the run's length.
4. Call 1 opens the account flat with its cash, and names no writer and no time. Opening it again is the same bytes and is done. Nothing else opens an account, so a lost log never reads as a new one.

Format 1 stays readable in every later release, because a shadow account's log outlives them. `tests/fixtures/simulated` holds a committed log.

##### How a call reads and writes the log

Every call first reads the log forward from the newest call it knows, and takes in each blob that follows from the one before it, whoever wrote it. So two instances take turns on one account as they would on a broker's. A process's first call lists the whole log.

A read of the log that the store does not answer is tried again until 20 seconds after the call began, and the call then raises. A submit sends no write once those 20 seconds have passed, or its order's last moment where a read was refused while it waited, and answers that nothing was sent. A blob that is not there is an answer, so the read for the next number is not tried again. [Rule 1](../design.md#rule-1-a-write-s3-refuses-or-does-not-answer) says why the time counts from the call's start, and what a read left hanging costs.

**Table:** What a call does with what it finds in the log

| What it finds | What the call does |
| --- | --- |
| A blob whose events, applied to the account before it, give the account it holds | Takes it in |
| A blob of a later format, one that is not canonical, or one that is not the call before it with its events applied, such as a fill that is not of its order | Halts, and so does every later call |
| A gap, at a process's first call, which lists the whole log | Halts, and so does every later call. A process that has read the log asks for the next number alone, so it does not see a gap there and can store a call in it. Its own next call then halts on the call after the gap, unless that one still follows |
| Its own create refused, or with no answer | Raises, and nothing this process remembers changes. The next call finds whether the blob landed. One that lands after the close is an order the account took in time, and its fill is kept as unmatched and halts where recover had given that order up as lost |
| Its number holding these same bytes | The create is done, since its first answer was lost |
| Its number holding another call, or a store that says the create raced another and did not land | Starts over on what it then reads, up to 100 times, and then raises with nothing changed |

**A lost newest call is not seen here.** The log then reads as the account before it. A lost fill comes again at the next call. A lost order's id goes to the next order, and two things find it: recover's comparison with the journal, which is [#145](https://github.com/l3a0/ithildin-runtime/issues/145)'s, and the journal's refusal of an order id it already holds. The bucket refuses a delete under `sim/`.

The simulated broker's adapter reads and writes it through a `BlobStore` the entry point hands it, so execution's own outputs are the same whichever broker it holds. Backtest and shadow use the same form, so an order still resting when a shadow run ends is there in the next run, or on a new VM. Each simulated account has its own lease and kill switch, so a backtest never shares the paper account's.

This form has four prices.

1. Each call costs one read for the next number, and one more for each close it asks for, since it lets the log go to read one. On S3 a key that is not there reads as missing only to a role whose grant to list the bucket carries no prefix condition, since a read of one object carries no prefix, as `infra/test/bootstrap/roles.tf` says of the test role. To any other role it reads as access denied, and every call fails. [#11](https://github.com/l3a0/ithildin-runtime/issues/11) holds each role's grant.
2. Two instances halt on the clock where theirs differ by more than the time between their calls. One VM has one clock. Two VMs inside [the clock's bound](03-context-and-scope.md#what-halts-on-a-reading) can differ by up to twice it, so twice the bound has to stay below that time.
3. Nothing here keeps two processes from acting at once. The account's lease does, which `execution/lease.py` holds.
4. A process that starts reads the whole log, and reports nothing to the receive loop while it does. [How a log is read from its start](#how-a-log-is-read-from-its-start) says how. Two orders a decision leave three blobs, as `tests/test_simulated_log.py` counts over 100 decisions, so the 1,461 decisions of acceptance test 1 leave at most 4,384. The journal has more entries, and a start takes the older ones from checkpoints.

#### Account controls

Outside every run, account controls, the account's own blobs, hold `LEASE`, `OVERRIDE`, `RELEASE_BLOB`, `HALT_FILE`, the kill switch, each strategy's off switch, a fired loss stop and the hard caps blob. They sit at keys fixed by the account or the deployment under prefixes of their own, with the rules [The kill switch and the hard caps are blobs](07-deployment.md#rule-4-the-kill-switch-and-the-hard-caps-are-blobs) and [The runtime's credential does only what the rules need](07-deployment.md#rule-5-the-runtimes-credential-does-only-what-the-rules-need) give.

#### Where the plan, heartbeats and restart records sit, and what the lifecycle expires

`PLAN` sits under the run's prefix. `HEARTBEAT` and `RESTART_RECORD` sit under prefixes of their own, keyed by writer and time and by worker and restart count.

The bucket's lifecycle expires every key under `heartbeats/`, where on shadow and paper the log shipper saves refused log lines too, and the noncurrent versions a lease's rewrites leave under `leases/`, and nothing else. A snapshot a decision read sits under its run's prefix with data's other outputs and is recorded data, so no lifecycle rule may match it, as design.md's `### Data has a cost, except the data that cannot be recaptured` says. This holds for the buckets of shadow, paper and live. The test bucket's lifecycle expires everything, because its blobs are regenerable.

#### Split records and saved broker statements

Split records and saved broker statements are recorded facts. Wherever they sit, nothing may overwrite or silently drop one, every read verifies its checksum, and a copy leaves the machine from the first session. Split records are `src/ithildinruntime/data/splits.csv`, whose rows are only ever added and which `tests/test_data_files.py` pins row by row in CI. A read of it checks no checksum. What holds it is git, which keeps every version and checks each by its hash, so no resync or lifecycle rule can lose a row, and the file leaves the machine with every push. A [strategy bundle](../design.md#where-a-strategy-comes-from) may hold the rows of an instrument the file does not, and those are kept with the bundle. Every decision's snapshot names the SHA-256 of the bytes it read, or where a bundle adds rows, the SHA-256 of the two files' SHA-256s, so a replay names the version a decision used. The answers a row is read from stay outside this public repository, each saved once on the owner's machine, locked, and copied create-only to marketlake's backup bucket by `runtime.save_answer`. The ten answers of 2026-11-27 were saved and copied by hand before the command existed, and their copy holds no stored SHA-256. `src/ithildinruntime/data/split_answers.csv` lists each one's SHA-256 once its copy matched, and the loader halts every decision on a row citing a SHA-256 it does not list, so an answer a row cites as `sha256 <64 lowercase hex digits>` is read only once it has left the machine. `data/splits.py` names the other forms of a citation the loader halts on and those it does not catch. [Fetch and save what a row is read from](../what-a-person-runs.md#fetch-and-save-what-a-row-is-read-from) says how. marketlake's `actions/` ledger is not the place, for the reasons [#189](https://github.com/l3a0/ithildin-runtime/issues/189) records, among them a lifecycle rule in its `infra/live/bucket.tf` that expires a replaced version of the ledger after 30 days. No issue holds the place for saved broker statements yet. The list of held-out windows and the records of their loads are recorded facts too, and [Hold out a window, and load one](../what-a-person-runs.md#hold-out-a-window-and-load-one) says where each lives and how a lost record is put back.

### How recorded blobs are checked

S3 checks every blob at rest on its own schedule and repairs corruption from redundant copies, so no job of the platform's reads blobs back. Three checks remain, as [Faults are expected](../design.md#faults-are-expected-and-the-platform-checks-itself-while-it-runs) says.

1. Every write through `BlobStore` sends its SHA-256, and S3 refuses an upload whose bytes do not match it.
2. Before live, a recorded blob not found in the second account's bucket within a written bound raises an alarm that reaches the owner.
3. A restore drill restores to a scratch place and checks counts and checksums, on a schedule whose maximum interval sits beside the code. A mismatch it finds pages at once, and its reason names the key and both hashes or the prefix and both counts. A blob missing because of a removal under a legal duty to delete, such as a vendor's license terms, which appends its own record, is expected and no mismatch. Monitoring also pages when its last passing run is older than that interval, and a run that fails before it compares is no passing run.

This doc proposes, for [#11](https://github.com/l3a0/ithildin-runtime/issues/11), that it holds the restore drill and the replication alarm, their routes to the owner and their drills, which its body does not yet name. Each drill shows its alarm firing and leaves nothing in live's journal, captures or replica that a replay reads.

### File formats and keys

Two rules lean on exact bytes.

1. A deterministic stage that is run again must write the same bytes, because S3 refuses the second write and the worker then compares SHA-256s, alarming on a difference.
2. The journal chains each entry to the hash of the one before it.

Both fail if the same values can be written two ways, such as a different key order, a float printed with one more digit, or a time in another zone. So `core` defines the file form of every type, which [#22](https://github.com/l3a0/ithildin-runtime/issues/22) builds as this subsection describes.

#### Who writes and reads a blob

**One codec in `core` writes and reads every blob.** `core.encode` turns an object into bytes and `core.decode` turns bytes of a named kind back into an object. No worker, tool or test calls a JSON library itself. Two workers that each followed the standard library would differ: Python's `json` sorts keys by code point where RFC 8785, the JSON Canonicalization Scheme, sorts by UTF-16 units, and `Decimal(0.1)` carries fifty-five digits of the float behind it. Each field's type in `core` declares how the codec writes it, and `core`'s storage contract holds one key builder for each row of the key table below, so no module puts a key together from strings.

**The codec writes its bytes with a published RFC 8785 library rather than an encoder of its own.** The library is Trail of Bits' [`rfc8785`](https://github.com/trailofbits/rfc8785.py), a pure-Python implementation with no dependencies of its own, pinned at an exact version, 0.1.4, its latest release on 2026-11-08. A run of that version on Python 3.12 showed that it sorts keys by UTF-16 units, and that it refuses a `Decimal`, a NaN, an infinity and an integer whose magnitude is 2⁵³ or more, as [its source](https://github.com/trailofbits/rfc8785.py/blob/v0.1.4/src/rfc8785/_impl.py) also shows. It does print a float, so `core.encode` turns each decimal and each time into its string, and refuses a float before the library sees the value. The library only encodes, so `core.decode` parses with Python's `json` and checks the bytes by encoding what it parsed again.

The figure below is a component-level flowchart of the codec's two paths, in order.

```mermaid
flowchart TB
    subgraph writing["Writing a blob"]
        direction TB
        w1["A worker, tool or test hands core.encode an object"]
        w2["core.encode turns each decimal and each time into its string, and refuses a float"]
        w3["The rfc8785 library writes the bytes"]
        w1 --> w2 --> w3
    end
    subgraph reading["Reading a blob"]
        direction TB
        r1["core.decode parses the bytes with Python's json"]
        r2["core.decode encodes what it parsed again and compares the bytes"]
        r1 --> r2
    end
    writing ~~~ reading
```

The price is a third-party library on the path that writes the journal, where a change in its output would break the hash chain. A test encodes committed fixture values and compares the bytes, so an upgrade that changes them fails CI before it ships.

#### What a blob's bytes look like

**Every blob is canonical JSON.** The encoding follows RFC 8785, the JSON Canonicalization Scheme, for encoding, whitespace and key order, and adds rules of its own for numbers, times and empty fields.

1. UTF-8, with no whitespace outside strings, as RFC 8785 requires.
2. Object keys sorted by their UTF-16 code units, as RFC 8785 sorts them.
3. No JSON floats. RFC 8785 prints a number in its shortest double form, which cannot hold most decimal prices exactly, and it recommends a string for a number that needs more precision than a double holds. So every decimal quantity, such as a price, a share count, a dollar amount, a hedge ratio or a z-score, is a JSON string in plain decimal notation, such as `"123.4500"`. Integers below 2⁵³, such as a sequence number or a bar's volume, are JSON integers. Share counts are decimals, because a forecast's basket holds a fraction of a share of GLD, and test 1's account holds fractions too.
4. Every time the platform writes is UTC, in RFC 3339 with a `Z` and six fractional digits, truncated, such as `"2026-11-02T20:40:01.123456Z"`. A decision's time is UTC too, such as the 15:40 decision on 2026-11-02 at `"2026-11-02T20:40:00.000000Z"`. A session date is the exchange's trading date, such as `"2026-11-02"`, because it names a session rather than an instant.
5. A field with no value is `null`, never left out, so a reader can tell an empty field from a format that lacks it. A list keeps its order when the order means something, such as a plan's decisions, and is sorted by its key when it does not, such as a header's inputs, which is this doc's rule rather than RFC 8785's.

#### Why not another format

**Only canonical JSON passes both tests.** The first test is whether the same values give the same bytes across releases and languages, which both rules that lean on exact bytes need. A second test is whether a person can read a blob straight from S3.

**Table:** The formats weighed for the blobs, against the two tests

| Format | Same bytes for the same values | Readable from S3 |
| --- | --- | --- |
| Parquet | No. Its writer records its own version in each file, in [the footer's `created_by` field](https://github.com/apache/parquet-format/blob/master/src/main/thrift/parquet.thrift), so the same values change bytes across releases | No, it is binary |
| Protocol Buffers | No. [Its documentation](https://protobuf.dev/programming-guides/serialization-not-canonical/) says its serialization "is not (and cannot be) canonical" | No, it is binary |
| CBOR with [RFC 8949's deterministic encoding](https://www.rfc-editor.org/rfc/rfc8949#section-4.2) | Yes, with rules of the platform's own for decimals and times, as JSON needs too. RFC 8949 leaves the deterministic form of a decimal fraction to the application, and [the IETF's common profile](https://datatracker.ietf.org/doc/draft-ietf-cbor-cde/) expired as a draft | No, it is binary |
| Canonical JSON after RFC 8785, with the five rules above | Yes | Yes |

#### How a value received from outside is kept

**A value received from outside is kept exactly as it arrived.** A fill's quantity and price, a position, an open order's quantity, and marketlake's bar and quote values are stored as the decimal string the broker or marketlake sent, never passed through a float and never rounded, and so is a time received from outside, with its UTC instant written beside it.

The journal and the snapshot are the only records of what the broker and the market said, so a rounded copy would lose a value that cannot be recaptured: at four places, a leftover position of `0.00004` would record as zero, and the book replayed from rounded fills would drift from the broker's. A received value with more places than its field declares is flagged in the record, never rounded.

marketlake stores prices as 64-bit floats, so for its values "as sent" means the float's shortest round-trip text, `Decimal(repr(x))`, through one converter in `core` that never rounds. The converter refuses, rather than rewrites, a string in any form but ASCII digits with an optional minus, fraction and exponent, and the codec refuses a decimal past a size limit a test pins, so a hostile value cannot make a writer allocate gigabytes. A refused value halts its read, and the raw bytes beside it keep what arrived. `core.to_decimal` below is for computed values only, and a test pins that a five-place price and `0.00004` survive the round trip.

A received body is stored whole and unchanged, in a form canonical JSON can hold, a body that is not valid UTF-8 included. It is kept as exact bytes in one of two forms, with a field naming which.

1. A body that is valid UTF-8 is stored as text, which canonical JSON returns byte for byte.
2. Any other body is stored as base64.

A body that cannot be stored halts, and is held as a capture under [Rule 1: a write S3 refuses or does not answer](../design.md#rule-1-a-write-s3-refuses-or-does-not-answer).

#### Which clock a schedule follows, and how it becomes UTC

**Three rules are stated on the exchange's clock, and resolved to UTC once.** They follow New York's clock because the market does.

1. The host's timer, which starts the run before the session and stops it after the run's end, the later of the close and the plan's last ping-only entry.
2. The heartbeat check's cron expression.
3. The session-ready check's due time, which EventBridge Scheduler reads.

A rule written in UTC would move by an hour against the close each time the clocks change. So each is written as the exchange's local time, and one calendar function in `core` turns it into a UTC instant for each session. Each of the three also reads its own time zone data, so `tests/test_schedules.py` holds each to that function across a clock change and a half day. `runtime/deployment.py` pins all three, and takes each strategy's decision times from `IMAGE_SCHEDULES` in `core/accounts.py`.

**The calendar function takes the trading sessions as data.** `core` imports no calendar library, because the usual one, `exchange_calendars` 4.13.2, would pull pandas and numpy into every worker. The table of sessions and their closes is a committed data file, checked by its SHA-256, which a script regenerates from `exchange_calendars` at a pinned version. An early close is the case that matters: on 2026-11-27 the close is 18:00 UTC, three hours before a normal day's, so close−20 falls at 17:40 UTC that day and at 20:40 UTC on 2026-11-30.

Five rules hold the table.

1. A session missing from the table halts.
2. The table runs from before the oldest session any committed backtest or stress move reads through the end of the next calendar year.
3. The table names the range it covers, and a date outside it halts, since a missing input stops trading (hard limit 3).
4. The plan builder reports how many sessions the table has left, so an alarm can fire before a run meets its end. [#940](https://github.com/l3a0/ithildin-runtime/issues/940) sets that bound and builds the alarm.
5. A closure announced after the table was cut reads as a session with no data, which halts, since a missing input stops trading (hard limit 3).

A time stated as minutes before the close resolves through the same function from that session's close. Two such times are a strategy's close−20 decision and the market-on-close cutoff, which is close−12 in the hard caps this doc recommends, under Alpaca's close−10. The plan, every key, every timestamp the platform writes and every comparison hold only that instant.

The promotion job's schedule is a GitHub Actions cron, which runs in UTC, so its slots run from 23:00 to 12:45 UTC, after the session's stop and before the next session's timer in both summer and winter. A dispatch, or a slot GitHub delays, can fall at any time, so the job reads the clock itself, on New York's time. A run that starts between the session timer and the stop timer on a weekday promotes nothing, and one that reaches its record or pin write in that span waits.

#### How a computed value is rounded

**A value the platform computes is rounded once, in one place.** The types in `core` hold `Decimal`.

- A statistic is converted once, at the stage's output, by `core.to_decimal`, which rounds it half to even to the field's declared places. One computed in floats is taken in the float's shortest form first. The alpha model computes its hedge ratio and z-score in `Decimal` at 28 digits, inside a context of its own, and decides on the unrounded values.
- Portfolio construction rounds each leg's shares to the nearest step, the account's `share_step` for a target and nine places for what was wanted, with half a step going toward zero. A target that the rounding would take past a limit is rounded toward zero instead, in every leg. It is one division of exact products, so a target exactly on a step is kept, as [How a target is sized](05-building-blocks.md#how-a-target-is-sized) says.
- The risk gate, the order manager, `Journal.replay` and reconciliation compute in `Decimal` throughout, and the quantity journaled for an order is the exact string the broker adapter sends and the gate checks.

A `dict` field's values take the declared places of their value type, such as a share count in `TargetPortfolio.shares`. A field's declared places never shrink in a later release.

The price is that a value computed in floats that falls exactly on a rounding boundary can round differently under another release's numeric library. A run never mixes releases, because a worker on another release halts with "release changed", so the difference can appear only between runs, where the header's `release` explains it.

#### What an output file holds

**Every output file has a header and a body.** Each output file is one object with two members, `header`, the `BlobHeader`, and `body`. The body holds two fields: `entries`, a list of the stage's own kind of record, and `trade_nothing`, the mark that means hold every position and send no order. Portfolio construction halts on an input that carries it, because a target portfolio has no form for that. A body that carries the mark holds no entries, and the codec refuses one that holds both. A reader halts on a body with no entries and no mark, as [An absent, stale or empty input halts](../design.md#rule-6-an-absent-stale-or-empty-input-halts) says. The header's `format` is a number per kind, raised when that kind's fields change. Of the types in `core`, a plan, a lease, a heartbeat, a restart record, a journal entry and the supervisor's five records, the run's stop, the run's halt, its start record, a strategy's halt and a match record, and the restart cap record the host's failure handler writes, are each stored at a key of their own rather than as a stage's output file, and each carries a `format` field of its own instead. A `HaltRecord` travels inside a `DecisionResult`, whose header names its format. Any other blob stored at a key of its own, such as a snapshot of the folded journal, a halt held in a folder, an override or a release, gets a format from the issue that defines it, because the data engineer in [the charter](../team-charter.md#data-engineer) vetoes a recorded format with no schema identifier. [A rollback is a pin to an earlier digest](07-deployment.md#rule-6-a-rollback-is-a-pin-to-an-earlier-digest) requires that each release writes only formats the release before it can read. Each hash is lowercase hex SHA-256, and each writer sends it as the upload's SHA-256 checksum, so S3 checks it before it stores the blob.

#### The hard caps blob

Each account's hard caps are one blob at `accounts/<account>/caps.json`, which a person writes by hand. So it is read by `core.parse_caps` rather than the codec, which refuses bytes that are not canonical, and spaces and any order of fields are allowed. The figures here are made up.

```json
{"format": 1, "account": "paper", "limits": {"max_order_qty": {"GLD": "10"}, "max_position": {"GLD": "5"},
  "max_gross": "1000", "max_open_orders": 4, "loss_stop": "50", "moc_cutoff": 15,
  "share": "0.02", "stress_move": "0.2", "stress_low": "0.1", "stress_high": "0.6",
  "stress_vintage": "<64 hex digits>", "stress_through": "2026-11-20", "stress_max_age_days": 365, "share_step": "1"}}
```

**Table:** Each field of `limits`, its form and what it holds

| Field | Form | Holds |
| --- | --- | --- |
| `max_order_qty`, `max_position` | An object of one decimal string per instrument, the same instruments in both, each named in at most 80 printable characters | Shares, the first at or above the second |
| `max_gross`, `loss_stop` | A decimal string | Dollars. The second is above zero |
| `max_open_orders` | A JSON integer | Orders |
| `moc_cutoff` | A JSON integer | Minutes before the close |
| `share` | A decimal string | The share of V one stranded leg may lose, strictly between 0 and 1 |
| `stress_move` | A decimal string | The stress move, as a fraction, at or above the one its record holds, and for a strategy with a leg that tracks the S&P 500 or the Nasdaq-100 at or above the floor that [Write the caps of a strategy that holds a fund on the S&P 500 or the Nasdaq-100](../what-a-person-runs.md#write-the-caps-of-a-strategy-that-holds-a-fund-on-the-sp-500-or-the-nasdaq-100) gives |
| `stress_low`, `stress_high` | Decimal strings | The sane range of the stress move, both ends allowed. For a strategy with such a leg `stress_low` is that floor, so a later `stress_move` below the floor halts, as [Write the caps of a strategy that holds a fund on the S&P 500 or the Nasdaq-100](../what-a-person-runs.md#write-the-caps-of-a-strategy-that-holds-a-fund-on-the-sp-500-or-the-nasdaq-100) says |
| `stress_vintage` | 64 lower case hex digits | The SHA-256 of the vintage the stress move was measured over, which names [its record](#the-stress-moves-record) |
| `stress_through` | `YYYY-MM-DD` | That vintage's last session, as the record holds it |
| `stress_max_age_days` | A JSON integer from 1 to 365 | How many days past that session a decision may still use it |
| `share_step` | One of the ten decimal strings `1`, `0.1` and so on to `0.000000001` | The step a share count moves in on the account, which is the broker's rule and no limit. Portfolio construction rounds each target to it |

A decimal string is plain digits with an optional minus and fraction, with no exponent. An integer is below 2**53 in size. The blob is at most 65,536 bytes. Any other section may sit beside `limits`, and this reader reads none of them. Four more top-level fields sit beside `limits`. `holding_causes`, a list of the cause words that hold the account, is read by `core.holds`, and `release_needs_blob`, whether a person's clear needs the owner's release blob, by `core.release` and `core.holds`. Each reads as every cause holding, or as set, wherever it is absent or cannot be read, as [Say which faults hold the account](../what-a-person-runs.md#say-which-faults-hold-the-account) says. `broker_account`, the pins of the broker account's settings, and `whitelist_read`, whether paper reads its whitelist of withdrawal addresses, are read by the account check, as [The session account check](../design.md#the-session-account-check) says. A refused `broker_account` halts, and `whitelist_read` reads as `true` unless it is `false`. Nothing reads `reasons`, why each value sits where it does.

A blob that cannot be read halts every order, naming what is wrong: bytes that are not JSON, a key given twice, another `format`, another account's blob, a missing or unknown field of `limits`, or a value out of its range. The halt shows little of a long value, and nothing of the account the blob names. A release rolled back past a field a newer one added halts on it too, so trading stops until the field goes.

#### The drill faults blob

A drill's faults for one run are a blob at `runs/<deployment>/<run>/drills/faults.json`, which a person writes by hand. So `read_drill` reads it rather than the codec, and takes each time written with a `Z`, to the second or with up to six fractional digits. It reads four formats.

1. Format 1 holds `cancels` alone, the lost cancel confirmations [Drill the late cancel under a pulled switch](../what-a-person-runs.md#drill-the-late-cancel-under-a-pulled-switch) writes.
2. Format 2 holds `cancels`, `orders` or both. `orders` names one decision's orders that the simulated broker rests unfilled, which [Drill the day order's window on shadow](../what-a-person-runs.md#drill-the-day-orders-window-on-shadow) writes.
3. Format 3 holds one or more of `cancels`, `orders` and `fills`. `fills` fails every read of the broker's fills until a UTC time, which [Drill the sync thread's alarm on shadow](../what-a-person-runs.md#drill-the-sync-threads-alarm-on-shadow) writes.
4. Format 4 holds `orders` alone, and names one order whose request the simulated broker loses. That order stays in doubt past its session, until the next trading session's start gives it up, which [Drill an order given up as lost on shadow](../what-a-person-runs.md#drill-an-order-given-up-as-lost-on-shadow) writes. An order's id names no order type, so the reader checks that there is one order and leaves its type to the drill's steps.

A run's faults blob is written once, so each drill that writes one runs in a session where no other drill writes one, as the run order in [Drill shadow before paper's gate](../what-a-person-runs.md#drill-shadow-before-papers-gate) says.

#### The move drill blob

The move flag a drill plants in shadow's data for one run is a blob at `runs/<deployment>/<run>/drills/move.json`, which a person writes by hand too. So `read_move_drill` in `core/drills.py` reads it rather than the codec. It sits in `core` rather than beside `read_drill` in the broker's `faults.py`, because no module may import from `execution/brokers` unless the order sweep's `ALLOWED` in `tests/support/order_sweep.py` names that import, and it names none in data's worker. It holds four members: `format`, which is 1, `decision_at`, a time written as `read_drill` takes one, `instrument`, one the run reads, and `multiple`, a string of digits above 0. Shadow's data worker reads it at each decision, as `ShadowMoveDrill` in `runtime/data_worker.py` says, and names it in the header of the snapshot it reads at the decision the blob names, and at every decision where it refuses the blob. Data's result names the blobs that shaped the capture that counts, and any blob that halts the decision. Its `format` moves apart from the faults blob's, so a change to one never refuses the other. [Drill the move flag on shadow](../what-a-person-runs.md#drill-the-move-flag-on-shadow) gives its steps.

#### The kill switch's body

The kill switch is a blob at `accounts/<account>/switch.json`, which the `ithildin` tool writes and a person may write by hand. Execution reads only that the blob stands, so any body stops trading. The tool reads the body, through `core.read_body`, as one of three cases.

1. A body in the codec's canonical form, with `format` 1, the account and at least one entry, reads as its entries. Each entry holds a name of 1 to 64 lower-case letters, digits and hyphens, and 1 to 8 pulls, each with its reason, the tool's UTC time and a random value in hex. A switch holds at most 32 entries.
2. A JSON object that holds `entries` or `format` and is not case 1 cannot be read. It still stops trading, and no clear by name deletes it, which [#554](https://github.com/l3a0/ithildin-runtime/issues/554) carries.
3. Any other body, such as the tool's body from before named entries or a body a person wrote by hand, reads as one entry named `unnamed`, with the first 1,000 characters of the old body's `reason` where it has one, and its `nonce` where that is 1 to 64 lower-case hex digits, or otherwise the first 32 hex digits of the body's SHA-256. So two bodies written by hand with different bytes and no such `nonce` carry different random values, and a clear of `unnamed` refuses a second one that lands after its first read.

The tool writes every entry back with each pull or clear, on the tag it read, so a write by hand that replaces the body drops every named entry. The switch stays pulled, and [`ithildin switch clear`](../what-a-person-runs.md#ithildin-switch-clear---account-a---name-n---reason-why) says how a later clear refuses to delete over the dropped entries.

#### The stress move's record

Each measurement of a strategy's stress move is one `[[record]]` table of `core/stress_moves.toml`, a tracked file the release carries. A record is never removed or changed, so `tests/test_stress.py` pins every one by hand. A [strategy bundle](../design.md#where-a-strategy-comes-from) carries the records of its own strategies, which are read after the file's. One found wrong gains `withdrawn` with the reason, and no longer counts toward the largest m.

A record is named by its strategy and its vintage, which is the SHA-256 of the bars the measurement read. The hash is over one UTF-8 line for each bar, in order of instrument and then of session. A line holds the instrument, the session, the partition's key and the partition's SHA-256, joined by tabs and ended by a newline. The bucket's version is left out, so a run on the bucket and one on a copy agree. The lines name the legs, so the vintage fixes them. The record keeps the hash and not the lines, so it can confirm which partitions a run read and cannot list them. The record holds no price, because the source's terms keep its bytes out of this repository.

**Table:** Each key of a record, what it holds and who reads it

| Key | Holds | Read by |
| --- | --- | --- |
| `strategy`, `instruments` | The strategy's name, and its legs in order of name | The hold |
| `vintage` | The vintage's SHA-256 | The hold |
| `through` | The last session, a date | The hold |
| `stress_move` | m, a decimal string of eight places | The hold and the command |
| `leg`, `moved_from`, `moved_to` | The move that set m | The hold reads `leg`, and the command all three |
| `one_session`, `one_session_leg`, `one_session_on` | The largest one-session move | A person, and the reader `one_session` |
| `series` | A table for each series of each leg: `instrument`, `first`, `last`, `basis`, and `source` and `source_as_of` where the bars have them | A person, and the reader its `instrument` and `last` |
| `left_out` | A table for each move left out: `instrument`, `sessions` (1 or 2), `moved_from`, `moved_to` | A person |
| `flagged` | A table for each flag the read raised: `instrument`, `session`, `field`, `rule`, and `what`, which the person who commits the record fills in | A person |
| `manifest`, `measured_on` | The SHA-256 of the manifest the run read, and the run's date | A person |
| `withdrawn` | The reason, on a record found wrong, and absent on any other | The hold, and the reader |
| `splits` | The SHA-256 of `data/splits.csv` as the measure read it, or where a bundle adds rows, the SHA-256 of the text `<that file's SHA-256> <the bundle's file's SHA-256>`, absent on a record measured before that file existed | A person |
| `split_rows` | A table for each split row of the record's instruments those files held: `instrument`, `first_session`, `new_shares`, `old_shares`, present only beside `splits` | A person |

The reader refuses each of these as a halt naming the file, and the record and the key where the fault is in one. No halt names the folder the file sits in.

1. A file that is absent or cannot be read, such as one that is not TOML.
2. A key it does not know, or one left out. `withdrawn`, `splits` and `split_rows` may be left out, and `split_rows` with no `splits` is refused.
3. A value of another form, such as an m at or below zero or a flag with an empty `what`.
4. A `leg` that is none of the record's instruments, because the hold counts a record by its leg.
5. A `one_session` above `stress_move` on a record that is not withdrawn, because m is the larger of the largest one-session move and the largest two-session move. A record withdrawn for that reason still reads, so the file can say it was found wrong.
6. A `through` that is not the last session of each leg's `series`, because the stress move's age counts from it.
7. Two records of one strategy and vintage.

The risk and portfolio workers' entry points take the file's path and hand on the records or the halt. The price is that a partition marketlake rewrote with the same close makes a new vintage, whose record has to be measured again.

[How the stress move is measured](05-building-blocks.md#how-the-stress-move-is-measured) and [How the caps are held to the stress move's record](05-building-blocks.md#how-the-caps-are-held-to-the-stress-moves-record) say what writes a record and what reads it.

#### The ranges of a broker's records

`execution/records.toml` is a tracked file the release carries, at `format = 1`. It names exactly the kinds on the closed list, `fee`, `interest` and `dividend`, each with a `least` and a `most` in US dollars as quoted strings of at most two places, a debit below zero. A record of its kind moves the book's cash only inside that range, and never at zero. A file that cannot be read, of another format, naming other kinds, or holding a bound of another form or a least above its most halts every decision at recover and at the send stage, and [What recover does, step by step](06-runtime.md#what-recover-does-step-by-step) says how a record is sorted. The fold reads no range, so a range moved later changes no entry already journaled. The price is that each range is one fixed amount for every account and bounds one record at a time, so a dividend grows past its range as the position grows, and halts until a pull request raises it, and many records each inside their range move the cash with no bound on their sum.

#### How a journal entry is hashed and checked

**A journal entry hashes its whole blob.** Each entry is one blob holding `seq`, `format`, `built_at`, `prev_hash` and `body`. Its hash is the SHA-256 of those bytes exactly as stored, which the next entry carries as its `prev_hash`, and the first entry of an account carries sixty-four zeros. A hash of the body alone would leave an entry's number and its link outside what the next entry vouches for.

The figure below is a C4 code diagram.

```mermaid
flowchart LR
    e1["An account's first entry carries sixty-four zeros as its prev_hash"]
    e2["Entry 2 carries the SHA-256 of entry 1's stored bytes as its prev_hash"]
    e3["Entry 3 carries the SHA-256 of entry 2's stored bytes as its prev_hash"]
    e1 --> e2 --> e3
```

A blob cannot hold its own hash, so `JournalEntry.hash()` computes it as the SHA-256 of the entry's canonical encoding, and it is the one function that does. A reader trusts that hash only because `core.decode` refuses bytes that are not the canonical encoding of what it parsed, so the hash of a decoded entry is the hash of the bytes S3 returned. A reader also checks three things, and halts otherwise.

1. That those bytes are the canonical encoding of what it parsed.
2. That each key's number equals the `seq` inside it.
3. That it knows the entry's `format`.

Beside those three, the reader halts on a `prev_hash` that is not the hash of the entry before it and on a gap in the numbers, as [Rule 8](../design.md#rule-8-the-journal-is-the-one-numbered-log) says, on a key listed at or below the entry last read, and on any key under the journal's prefix that is not an entry's. A number a listing left out is a gap where its own key holds nothing, because a folder listed beside a writer can miss an entry. It skips `journal/<account>/checkpoints/`, where the journal's checkpoints sit, because it reads each entry from its own key. [How a log is read from its start](#how-a-log-is-read-from-its-start) says what a start does with them.

#### How a log is read from its start

A process that starts holds nothing of the account's journal, so its first view has to take in every entry. After the run's stop, that read has 30 seconds, because nothing beats once the receive loop has ended, and the host's watchdog ends a process whose last beat is older than that. Two things keep it inside them. A start takes the older entries from checkpoints, and it reads the rest 16 at a time.

##### What a start reads from the journal's checkpoints

A checkpoint is one blob that holds the stored bytes of 500 entries in a row, one entry a line. The first holds entries 1 to 500, the next 501 to 1,000, and so on, each at a key named for its last entry. A start takes five steps.

1. It lists the checkpoints past the last entry it has folded.
2. It reads the next one, and checks each of its entries as it checks any entry, the link from the entry before the first included.
3. It reads the checkpoint's last entry from its own key and compares the two hashes. Each entry's hash covers the one before it, so equal hashes mean the checkpoint holds the journal's own bytes throughout. Only then does it fold any of them.
4. Where the checkpoint is missing, cannot be read, is in a format this release does not know, or fails a check, it reads that checkpoint's 500 entries from their own keys. Then it goes on with the next checkpoint.
5. After the last checkpoint it lists the entries past it, and reads each from its own key.

One case halts the start, and it shows in step 4. An entry's own key holds nothing, so the start looks at each checkpoint past that entry. Where one's last entry is gone from its own key too, and the checkpoint passes every check on its own entries, the journal once held those entries and lost them. The book may then lack a fill. A read S3 does not answer there stops the start until the next try, because going on without it could go on past a loss. A journal that lost nothing never gets there, since a checkpoint is stored only after every entry it holds.

A start also goes on past lost entries once other entries have taken all their numbers. It cannot tell a right checkpoint from a wrong one that passes every check, so it takes the checkpoint as bad and reads the journal's own entries. A start on this release halts before it can write that entry, so in practice it takes a rollback to a release that skips checkpoints, or a command run from a checkout of one. The compare of the book with the broker halts the account where the lost entry moved a position, an open order or cash, and the daily report pages the loss.

A start that a failed read cuts off keeps what it has folded, and goes on with the next checkpoint when it is tried again. Once a view has reached the newest entry, later views read on from there and ask for no checkpoint. Three reads never use one: `Journal.read`, `Journal.survey`, which the daily report makes, and a view at an earlier entry.

The supervisor writes the checkpoints after it has stored the run's stop, on shadow, paper and live. It writes each whole run of 500 entries that has none, so one missed on another day is made up. It reads the entries from their own keys, and stores the blob only where a start's own check of it passes. The same entries always give the same bytes, so two supervisors cannot disagree. A fault while it writes leaves the stop and the exit as they were, and one line in the host's log. The host takes the session as over once the supervisor exits, so until the write ends, which on most days is one listing or one blob, a worker that restarts too often still counts against its restart cap. No checkpoint sits at entry 1, whose key a policy refuses every runtime role.

##### How long a killed supervisor takes to its first heartbeat

A person who kills a hung supervisor waits for its first fresh heartbeat, and pulls the kill switch where none comes in time. That wait is 2 minutes, in [Bring back a supervisor whose heartbeat stopped](../what-a-person-runs.md#bring-back-a-supervisor-whose-heartbeat-stopped). A restarted supervisor stores no heartbeat until it has read the journal, so the time it needs grows with the journal.

On 2026-12-28 shadow's supervisor [needed about 31 seconds](https://github.com/l3a0/ithildin-runtime/issues/784#issuecomment-8163786379), at 1,541 entries. That leaves a margin of about 89 seconds. The table estimates about 71 seconds at 4,000 entries, which leaves about 49.

**Table:** What a killed supervisor does before its first heartbeat, in seconds

| Part | At 1,541 entries | At 4,000 entries, by estimate |
| --- | --- | --- |
| The unit waits before it restarts the container | 15 | 15 |
| The container starts | about 7 | about 7 |
| The checks at the start read the journal | about 9 | about 29 |
| The check on a registered sample reads each entry since the first one opened | there was none | about 20 |
| Together | about 31 | about 71 |

1. **The container's 7 seconds** are what execution's container [took on shadow's VM](https://github.com/l3a0/ithildin-runtime/issues/154#issuecomment-7969467685). The 9 seconds are what is left of the measured 31.
2. **The 29 seconds** scale the 9 up to 4,000 entries, which gives about 23, and add a quarter for a fifth read. Four checks each read the journal once. A fifth reads it where a halt was ever stored for a strategy, and the drill did not note whether it ran.
3. **The 20 seconds** are for a [registered sample](#the-two-records-of-a-sample) that opened at the first entry. They take about 5 milliseconds an entry, which is [an estimate](https://github.com/l3a0/ithildin-runtime/issues/842#issuecomment-8005141074) too. That read uses no checkpoint.

`test_a_restart_reads_the_journal_four_times_before_its_first_heartbeat` in `tests/test_supervisor_checkpoints.py` and `test_a_start_with_an_open_sample_reads_the_entries_since_its_opening_once_more` in `tests/test_retiring_check.py` count these reads.

On a usual day the parts fill 2 minutes at about 8,000 entries. On a day when S3 answers at half its usual speed the reads take twice as long, while the unit's wait and the container's start stay the same, and the parts fill them at about 4,000. So the kill is measured again once shadow's journal passes 4,000 entries. Paper's journal is shorter and grows as fast, so shadow's gets there first. Nothing tells anyone of that count yet, and [#950](https://github.com/l3a0/ithildin-runtime/issues/950) holds both the notice and the measurement.

The estimate errs long while the older entries sit in checkpoints, because those reads then hardly grow. Two cases can take longer than the table says.

1. **Entries in no good checkpoint.** Each of the four or five reads takes them from their own keys, at about 5 milliseconds an entry.
2. **A registered sample with sessions still to judge,** as after the close. The start reads the whole journal once more for each.

A wait that turns out too short costs a pull of the kill switch that was not needed. That pull cancels the resting orders, and stops every new one until a person clears it. So 1 minute could be too short, because the table's estimate of 71 seconds passes it.

The price of 2 minutes is a run that goes unwatched for longer. The 2 minutes come on top of the minute or so until monitoring pages, and the time a person takes to reach the VM. In all that time nothing halts the run where an order in doubt or an unsettled cancel passes its deadline. Execution still serves a pull of the kill switch, and still reads every stop before each send.

##### How the daily report checks each checkpoint

The daily report reads every entry from its own key once a session, and compares each checkpoint with what it read. Where one of its figures halts partway through the journal, or an entry is gone or fails a check, that read still goes on to the newest entry. Otherwise the first lost entry, which stays lost, would hide every later fault. It pages one of two faults. A lost or changed entry pages once, because it stays that way. A wrong checkpoint, which nobody can delete, pages at most twice, once while the journal reaches it and once while the journal ends before it, because a journal that comes to end before it may have lost its newest entries.

**Table:** What the comparison finds, and what it means

| What it finds | What it means |
| --- | --- |
| The checkpoint's own entries fail a reader's check | The checkpoint is wrong. No start uses it, and it says nothing about the journal |
| An entry's own key holds nothing, or holds bytes that fail a reader's check | The journal lost or changed that entry. The book may lack a fill |
| The checkpoint's own entries pass every check, and the journal holds another entry at one of its numbers, or none | The journal lost or changed an entry too. The supervisor stored that checkpoint only once it matched the journal, so the journal is what moved |
| S3 did not answer the read of an entry or of the checkpoint | Neither. The next day's report compares again |

The third row is how a lost newest entry shows once another entry sits at its number, because the journal then reads as whole. The comparison leaves out one check that a start makes, the link from the entry before the checkpoint's first. A checkpoint that fails on that link alone was right when the supervisor stored it, so it too shows that the journal moved. Numbers in a row that are gone or changed are one loss, and the page names the first of them the read can show. The price has three parts.

1. A later loss right beside one already paged pages nothing, and neither does one a single entry past a changed entry, whose next entry no longer links to it.
2. A loss is paged once more, under a later number, on a day S3 does not give the checkpoint that shows where it starts.
3. Once a loss has been paged, a read S3 refuses past it may be named on no page, because a figure that halts on the loss does not reach it. That loss's page has already asked for a pull of the kill switch.

A key in the journal's folder that is no entry's shows no loss, so the read goes on past it. It halts the report's figures that read past it, whose pages name it, and each start whose listing shows it. A start lists only what sorts past the last entry its checkpoints cover, a bad one included. The read ends at a gap of more than 500 numbers, because it asks for each missing entry by itself.

The report also pages each session while more than 2,500 entries sit in no checkpoint that holds exactly them, except on a backtest, whose supervisor writes none. Entries whose checkpoint S3 did not give that day count too, because a start may read them one by one as well. So do the entries of a checkpoint whose own entries the journal has since lost or changed.

The price is in two parts. Each entry is stored twice, about 28 MB a year at today's load, and a start from a checkpoint no longer notices an older entry that is gone or changed, other than a checkpoint's last, which waits for the daily report.

##### How many reads are under way at once

About four fifths of the time of reading entries one by one is spent waiting for S3's answer to each read. So `core.read_ahead` has 16 reads under way at once and hands the blobs over in order. The journal and the simulated account's log are both read this way. That log has no checkpoint, because it gains about 17 blobs a day.

1. **The checks do not change.** Each blob is still read, and checked in its turn, so a log with two faults halts on the earlier one. A read that fails raises when its turn comes, and the next view goes on from the last entry checked.
2. **A short read stays one at a time.** The first blob is read alone, and so are the rest where no more than 16 follow. So once the journal has been read, a view of the few entries added since starts no thread, and neither does a read of one entry.
3. **What is held is bounded.** At most 64 blobs are asked for and not yet handed over, whatever the log's length.

On 2026-12-22 a read of shadow's 1,149 entries from a laptop took 65 seconds one at a time and 4 seconds this way.

The price is up to 16 threads while the log is read, and up to 63 reads past the last blob a reader takes. The threads are daemons, so a process that ends does not wait for them.

What still grows with the journal is the fold of each entry into the view, which a checkpoint does not remove. [#843](https://github.com/l3a0/ithildin-runtime/issues/843) says how it is measured on the VM, and what date it sets. The daily report's own full read grows too, and [#393](https://github.com/l3a0/ithildin-runtime/issues/393) holds its limit.

Every journal format ever written stays readable by every later release, because the book can always be replayed from the first entry, even when a rebuild starts from a snapshot of the folded journal, and each format has a committed fixture entry and a test that replays it.

#### What a journal entry's body holds, and how a retry is recognised

The `body` holds a `kind`, the `writer` that built the entry, and that kind's fields. It is the record's own canonical JSON object with `kind` and `writer` added, so each decimal, time and byte string has the codec's one form.

##### The kinds of entry

**Table:** The kinds built so far, who writes each, and what it records

| Kind | Fields | Written by | What it records |
| --- | --- | --- | --- |
| `opening` | `account`, `cash` | Execution for a backtest, by [#146](https://github.com/l3a0/ithildin-runtime/issues/146). A person on shadow and paper | The account's opening cash, flat. An account's entry 1 and no other |
| `read` | `stage`, `decision_at`, `ref`, `at` | Execution | The stored file that holds a broker read, named before any value in it changes the journal, and when the read was made. A read nothing judged is named under the stage `execution/unjudged`, as [An order the broker once showed is never given up](06-runtime.md#an-order-the-broker-once-showed-is-never-given-up) says |
| `decision` | `deployment`, `run`, `decision_at`, `targets`, `orders`, `off`, `inputs`, `read`, `synced` | Execution | Every strategy's whole target, the planned orders in order, each strategy that was off, each input by name, and the entries it was planned on and synced through |
| `close` | `deployment`, `run`, `decision_at`, `strategy`, `fill`, `orders`, `inputs`, `read`, `synced` | Execution's send stage, before any order of it. Read from the release of [PR #921](https://github.com/l3a0/ithildin-runtime/pull/921) | What one decision closes of one strategy after the broker's own trade: one planned order for each leg still open. `fill` is the number of the `outside_fill` that started the close. The other fields are as a `decision` entry's |
| `intent` | `decision`, `order` | Execution's order path | One planned order, under the number of the `decision`, `close` or `suite` entry that plans it |
| `verdict` | `client_order_id`, `verdict`, `now`, `stop`, `close_entry`, `book`, `caps`, `caps_sha256`, `snapshot`, `constraints`, `valuation` | Execution's order path | The gate's answer, with the stress move it used, and all it was handed but the order, which the `intent` holds, and the stress records. `close_entry` is the number of the `close` that plans the order, and `None` for any other order |
| `abandoned` | `client_order_id`, `reason` | Execution's order path, and for an order that is `Sending` only the writer of its `sending` | Nothing was sent, and why |
| `sending` | `client_order_id` | Execution's order path | The order may leave now |
| `ack` | `client_order_id`, `broker_order_id`, `raw`, `cut`, `received_at` | Execution's order path | The broker has the order, with the bytes it sent |
| `rejected` | `client_order_id`, `reason`, `raw`, `cut`, `received_at` | Execution | The broker refused the order |
| `in_doubt` | `client_order_id`, `reason`, `raw`, `cut`, `received_at` | Execution's order path | No answer that settles the order, or one this release does not read, or a `sending` whose send stage ended with no answer journaled. `raw` is null where no plain bytes came |
| `lost` | `client_order_id`, `read`, `reason` | Execution's order path | A whole order list, asked for once the order's time in force ran out and named by its `read` entry, omits an order in doubt, so whether it was sent is unproved. The fold refuses one for an order a `row_cancel` names or an `unmatched_order` row carries the client order id of, and one whose list was asked for too early: before the session's close plus twice the clock's bound for a closing-auction order, and before midnight in New York at the end of the order's own session's day for an order for the day. Execution writes one only once neither the broker's answer to its submit nor a stored read of the broker since its `sending` shows it. The fold checks neither, because it reads no file and a journal that already holds such a `lost` must still replay |
| `fill` | `fill`, `read` | Execution | One fill, and the number of the `read` entry whose file holds it |
| `disputed_fill` | `fill`, `read` | Execution | A repeat of a fill whose content differs, kept beside the first. It holds the account until a `clear` of its number is released |
| `expired` | `client_order_id`, `filled`, `raw`, `cut`, `received_at` | Execution | The broker says the order ended with a part unfilled |
| `cancel` | `client_order_id`, `broker_order_id`, `attempt`, `cause` | Execution's order path | A cancel may leave now, by the broker's order id. `attempt` counts the order's `cancel` entries with this one, and `cause` is the number of the entry that caused it, which for a pair is the failing leg's newest entry |
| `cancelled` | `client_order_id`, `answers`, `filled`, `raw`, `cut`, `received_at` | Execution's order path, for its cancel and for the sync's lookup of an order whose cancel is unsettled | The broker confirms the cancel, or a lookup finds the order cancelled with the journal's fills. `answers` is the number of the `cancel` entry it answers |
| `cancel_refused` | `client_order_id`, `answers`, `reason`, `raw`, `cut`, `received_at` | Execution's order path | The broker refused the cancel, and its copy shows the order still working |
| `cancel_answer` | `client_order_id`, `answers`, `reason`, `raw`, `cut`, `received_at` | Execution's order path, as for `cancelled` | An answer to a cancel that settles nothing, in the platform's own words: lost, cut, pending, not sent, filled first, or one that contradicts the record. `raw` is null where no plain bytes came |
| `row_cancel` | `broker_order_id`, `client_order_id`, `read`, `attempt`, `cause` | Execution's kill switch pass, through its order path, by [#305](https://github.com/l3a0/ithildin-runtime/issues/305) | A cancel by the broker's id alone may leave now, of a row the `read` entry named listed that no cancel by client order id reaches. `client_order_id` names the order the journal holds in doubt that the row lists, which stays `InDoubt`, or is null for a row the journal does not hold or holds ended. `attempt` counts the `row_cancel` entries of the broker's id with this one. The fold refuses one whose id an order still open was acknowledged under, and one of an id whose earlier `row_cancel` no answer has settled or refused |
| `row_cancel_answer` | `answers`, `outcome`, `reason`, `raw`, `cut`, `received_at` | Execution's kill switch pass, and the sync's lookup of a pending one, through the order path | An answer to a `row_cancel`, or a lookup of its id, in the platform's own words. `outcome` is `settled` where the broker's copy shows the order ended, `refused` where the broker refused the cancel with the order working, and `open` otherwise, after which the cancel stays pending. It moves no order, and a second answer that settles one cancel is kept by the first one's number |
| `outside_record` | `record`, `read` | Execution | A record the broker booked on its own, a fee, debit interest or a dividend inside its range, which moves the cash |
| `unmatched_record` | `record`, `read`, `reason` | Execution | A record of the broker's that no rule lets reach the book, kept as it came. It holds the account |
| `unmatched_fill` | `fill`, `read`, `reason` | Execution | A fill the journal cannot give to any order it sent, kept as it came. It holds the account |
| `unmatched_order` | `order`, `read`, `reason` | Execution | An order the broker lists open under an id no `ack` mapped, kept as it came. It holds the account |
| `outside_fill` | `entries`, `strategy`, `source`, `off`, `record`, `reason`, `by` | `ithildin fill confirm`. Read from the release of [PR #876](https://github.com/l3a0/ithildin-runtime/pull/876) | A person brought the fills at `entries`, each an `unmatched_fill`, into one strategy's book. `source` is `broker` for the broker's own trade and `other` for any other. `off` is the number of the `strategy_off` entry whose switch-off stood, and `record` the SHA-256 of the owner's blob that confirms it. It moves the strategy's position and cash at the broker's own quantities and prices, and counts only while that blob reads back and says the same, as [How a confirmed fill enters the book](05-building-blocks.md#how-a-confirmed-fill-enters-the-book) says |
| `stop_fired` | `firing`, `deployment`, `run`, `decision_at`, `reading`, `reason` | Execution's latch, or `ithildin stop clear` completing a firing before its clear, through the one decision `journal/stop.py`'s `owed` makes for both | The loss stop fired, under a random id its blob carries too, with the reading past its stop or none where `reason` says why |
| `stop_stored` | `fired`, `etag` | Execution's latch, or `ithildin stop clear`, the same way | The blob with that tag holds the firing at entry `fired` |
| `stop_cleared` | `fired`, `reason`, `by` | The `ithildin stop clear` command, by [#351](https://github.com/l3a0/ithildin-runtime/issues/351) | A person cleared the firing at entry `fired`, whose blob is then deleted. `reason` is the person's, and `by` the caller's ARN as AWS's STS gives it |
| `pause` | `deployment`, `run`, `since`, `strategies`, `reason`, `boots`, `ended` | The supervisor | A run that stopped with no clean-shutdown record, from its last journaled decision or `null` where the journal names none, and each strategy held. It covers the boot names it holds, or the run's own end, and nothing else. A boot name is a failed read of today's start records, or the boot of the session's unplanned replacement of the VM past its limit of 1, and a pause journaled before 2026-12-15 may name the boot of a machine then judged lost. It moves no order |
| `takeover` | `tag`, `count`, `holder`, `expired`, `since`, `orders`, `late` | Execution's order path, on a take of the account's lease | A take of a lease that expired unrenewed, at any tag but the one the taker's process kept, or of any lease whose takeover is owed, before the taker acts. It names the tag it rewrote, the count it wrote, the holder the takeover is owed from and when its lease ran out, or none after a person's clear, the broker's order list it stored from `since`, and each order still `Sending` or `InDoubt` that the list omits. The fold refuses an `ack` for any of those while it is still sending or in doubt, as a late order under an older lease |
| `switch_done` | `switch`, `pulled_at`, `read` | Execution's kill switch pass, by [#237](https://github.com/l3a0/ithildin-runtime/issues/237) | The kill switch's cancels are done for the pull its blob's tag and stored time name, since two pulls of the same bytes can share a tag, and two such pulls within one second read as one: the `read` entry it names listed no open order, and the journal held no order that had not ended. A second one for one pull is kept by its first number and moves nothing |
| `clear` | `firing`, `release`, `reason`, `by` | The `ithildin halt clear` command, by [#351](https://github.com/l3a0/ithildin-runtime/issues/351), and the supervisor for a retired strategy's halt once the first session of a newer registration's sample has come, by [#915](https://github.com/l3a0/ithildin-runtime/issues/915) | A person, the caller's ARN `by` names or the one who opened that sample, cleared the firing `firing`: an account halt's name, `<strategy>/<name>` for a strategy halt, or the number of an unmatched entry or a `disputed_fill`, naming the SHA-256 of the owner's release blob as `release`, or none. It moves nothing. The release test in `core/release.py` reads it, and every clear is kept under its own number, and an unmatched entry or a `disputed_fill` counts only the clears journaled after it |
| `hold` | `firing`, `reason` | Execution, where a fault of a holding cause writes its halt in the account's halts folder, and recover, for any halt there that no entry names, by [#309](https://github.com/l3a0/ithildin-runtime/issues/309). Only execution with a broker writes one | The account is held by the halt `firing`, an account halt's name, until a `clear` of it passes the release test. `reason` is the fault's own, or that recover found the blob with no entry. It moves nothing. The fold keeps the first entry of each firing by its number, and a second changes nothing |
| `switch_pull` | `switch`, `pulled_at`, `reason`, `by` | `ithildin switch pull`, by [#352](https://github.com/l3a0/ithildin-runtime/issues/352). Read from the release of [#351](https://github.com/l3a0/ithildin-runtime/issues/351) | A person pulled the kill switch, the pull its blob's tag and stored time name, as `switch_done` names one. It moves nothing, because the blob is what stops trading. The tool writes `switch_pull_named` in its place from [#533](https://github.com/l3a0/ithildin-runtime/issues/533) on, and the fold still reads this kind |
| `switch_clear` | `switch`, `pulled_at`, `reason`, `by` | `ithildin switch clear`, by [#352](https://github.com/l3a0/ithildin-runtime/issues/352). Read from the release of [#351](https://github.com/l3a0/ithildin-runtime/issues/351) | A person cleared the pull it names, journaled before the delete on that tag. It moves nothing. The tool writes `switch_clear_named` in its place from [#533](https://github.com/l3a0/ithildin-runtime/issues/533) on, and the fold still reads this kind |
| `strategy_off` | `strategy`, `off`, `stored_at`, `reason`, `by` | `ithildin strategy off`, by [#352](https://github.com/l3a0/ithildin-runtime/issues/352). Read from the release of [#351](https://github.com/l3a0/ithildin-runtime/issues/351) | A person switched one strategy off, by the tag and stored time of the `off.json` version it wrote, since the storage port names no S3 version. It moves nothing, because the send reads the blob before each order |
| `strategy_on` | `strategy`, `off`, `stored_at`, `reason`, `by` | `ithildin strategy on`, by [#352](https://github.com/l3a0/ithildin-runtime/issues/352). Read from the release of [#351](https://github.com/l3a0/ithildin-runtime/issues/351) | A person switched one strategy back on, naming the `off.json` it then deletes on that tag. It moves nothing |
| `switch_pull_named` | `switch`, `pulled_at`, `name`, `nonce`, `created`, `reason`, `by` | `ithildin switch pull`, by [#533](https://github.com/l3a0/ithildin-runtime/issues/533). Read from the release of [#535](https://github.com/l3a0/ithildin-runtime/issues/535) | A person pulled the kill switch under `name`, as one entry among others in the blob, on the version `switch` and `pulled_at` name. `name` is 1 to 64 lowercase letters, digits and hyphens starting with a letter or a digit, and never `unnamed`, the name the pulls from before named entries stand under. `nonce` is the pull's random value in lower case hex. `pulled_at` is a whole second, the grain the store gives and the fold compares at, on this kind and on `switch_clear_named`. `created` is true only where the command's own write created the blob and `switch` names the version that write made, and false where the command journals a version another cause wrote over it. It moves nothing |
| `switch_clear_named` | `switch`, `pulled_at`, `name`, `nonce`, `reason`, `by` | `ithildin switch clear`, by [#533](https://github.com/l3a0/ithildin-runtime/issues/533). Read from the release of [#535](https://github.com/l3a0/ithildin-runtime/issues/535) | A person cleared the entry `name`, on the version the command read, journaled before it rewrites the blob without the entry or deletes it. `nonce` is the newest random value the entry held, in lower case hex. For a body from before named entries that held no lower-case hex value of its own, such as one written by hand, that is the first 32 hex digits of the body's SHA-256, which names the version the clear read. The format admits an empty one, for [#554](https://github.com/l3a0/ithildin-runtime/issues/554)'s clear of every entry to name a pull whose random value nothing records, and no clear this release writes holds one. It moves nothing |
| `suite` | `deployment`, `run`, `started_at`, `decision`, `orders`, `stress` | A contract-suite run the owner starts in execution's container, through `python -m ithildinruntime.runtime.suite` | A run's planned orders, which belong to no strategy and carry `suite` where a strategy's name goes. `decision` names the session's `decision` entry whose quote and V the gate reads, and `stress` the strategy whose stress record holds the caps. The fold refuses one whose orders' ids do not carry its start, or whose decision is not before it in the same session |
| `suite_end` | `run`, `released`, `reason` | The run at its own end, or `release` once a run that ended without one has its orders settled | A run ended, as a session's clean-shutdown record does. `released` is true for a release. The first one of a run counts, and the next run starts only once every earlier run has one |
| `breaker_release` | `breaker`, `deployment`, `run`, `count`, `opened_at`, `clear`, `reason` | The broker's and the store's breakers in `execution/breaker.py`, by [#511](https://github.com/l3a0/ithildin-runtime/issues/511), from the first caller whose probe read answers once the breaker's hold has passed. Read from the release of [PR #667](https://github.com/l3a0/ithildin-runtime/pull/667) | A breaker closed and released the halt it stored. `breaker` is `broker` or `store`, `deployment` and `run` name the session, and `count` is the release's number among that breaker's releases in the session, from 1. `opened_at` is when the breaker first opened after its last release in the session, or after the session began, so a failed probe's reopening leaves it where it was. `clear` is the number of the `clear` entry that let this release go past the session's count, or empty for a release inside it. `reason` names the failures that opened the breaker and the read that closed it. It moves nothing, because the breaker's own halt is what stops new work, and the send's check for another writer lets it through |
| `sample_opened` | `registration`, `registration_sha256`, `strategy`, `decision_path`, `session`, `caps`, `caps_sha256`, `by` | `ithildin sample open`, before the run of the first session the sample counts starts. Read from the release of [PR #924](https://github.com/l3a0/ithildin-runtime/pull/924) | A registered sample opened on the account. It names the registration and the SHA-256 of its file, the version of the strategy's decision path, and the sample's first session. `caps` is the whole hard caps blob in force, whose stress moves the net cap is computed on, and `by` is who opened it. It moves nothing. The fold refuses a second opening while one sample is open, and a second of one registration |
| `sample_ended` | `opened`, `cause`, `reason` | The supervisor's [retiring check](06-runtime.md#what-ends-a-sample), by [#915](https://github.com/l3a0/ithildin-runtime/issues/915). Read from the release of [PR #924](https://github.com/l3a0/ithildin-runtime/pull/924) | A sample ended. `opened` is the number of its `sample_opened` entry, `cause` is one word and `reason` says it in full. It moves nothing, and the send's check for another writer lets it through |

A breaker stores nothing of its own beside `breaker_release`. Its failures and its opening live in the process, and the refusals it causes are halts each stage stores as its decision's result, as [Timeouts and breakers: how a breaker closes and its halt releases](../design.md#timeouts-and-breakers-how-a-breaker-closes-and-its-halt-releases) says. Its hold is a halt firing of the cause `broker_breaker` or `store_breaker`, under the account's halt key. A refused decision of recover or the send stage writes it where the caps' `holding_causes` lists the breaker's cause, and on live, whose caps set `release_needs_blob`, at the first decision the breaker refuses. Past the count, where its releases cannot be read, or where a release the journal holds breaks the count, it writes one whatever the caps say.

A `verdict` keeps the caps as the canonical bytes of the parsed `HardCaps`, with the SHA-256 of the blob they came from, because the owner rewrites that blob. The fold never decodes them, so a cap added later leaves old entries readable, and the blob's other sections stay out of entries nobody can delete.

The other kinds, such as `sort`, `sort_done`, `override` and `outside_order`, each arrive with the part that writes it. `clear` is read from the release of [#303](https://github.com/l3a0/ithildin-runtime/issues/303). The release of [#351](https://github.com/l3a0/ithildin-runtime/issues/351) rewrote `clear` and `stop_cleared` with `by`, and `stop_cleared` with `reason`, before any journal outside a test held either, and its `ithildin` tool is their first writer. That release also reads `switch_pull`, `switch_clear`, `strategy_off` and `strategy_on` one release before [#352](https://github.com/l3a0/ithildin-runtime/issues/352) writes them, and the tool's release check refuses an entry until every release still running reads its kind, as `core/readers.py` says. That table names the first reader of every kind, a worker's included, because `ithildin pin set` reads it too. The release of [#535](https://github.com/l3a0/ithildin-runtime/issues/535) reads `switch_pull_named` and `switch_clear_named` one release before [#533](https://github.com/l3a0/ithildin-runtime/issues/533)'s tool writes them, by the same rule. The release of [PR #667](https://github.com/l3a0/ithildin-runtime/pull/667) reads `breaker_release` one release before [#511](https://github.com/l3a0/ithildin-runtime/issues/511)'s breakers write it, by the rule below, so execution writes it only from a later release. The release of [PR #876](https://github.com/l3a0/ithildin-runtime/pull/876) reads `outside_fill` one release before `ithildin fill confirm` writes it, by the same rule. The release of [PR #921](https://github.com/l3a0/ithildin-runtime/pull/921) reads `close` one release before execution writes it, by the same rule. The release of [PR #881](https://github.com/l3a0/ithildin-runtime/pull/881) reads a `lost` of an order for the day at least one release before execution writes it, by the same rule, though `lost` itself is an older kind. `journal/switch.py` holds the one fold of the switch's four kinds, which says which pulls stand, and monitoring's replay and the tool's clear both read it. Where a stored time cannot order two versions, each settles the doubt toward its cheaper error, as [What the comparison reads](06-runtime.md#what-the-comparison-reads) says. A release reads a kind one release before any release writes it, so a pin back to the release before still reads what the journal holds, as [Each blob names what made it](../design.md#rule-5-each-blob-names-what-made-it) asks of a format. Shadow or paper may have taken no release that reads a kind and does not write it, and then has no such pin, as [What a merge that writes a new kind waits for](07-deployment.md#what-a-merge-that-writes-a-new-kind-waits-for) says. The six kinds `outside_record`, `unmatched_record`, `unmatched_fill`, `unmatched_order`, `lost` and `takeover`, the loss stop's three, the four of a cancel, `cancel`, `cancelled`, `cancel_refused` and `cancel_answer`, the two of a cancel by the broker's id, `row_cancel` and `row_cancel_answer`, `switch_done` and `hold` are the one exception: the release that first reads them also writes them, because no environment built a broker outside a backtest over a folder before [#207](https://github.com/l3a0/ithildin-runtime/issues/207)'s release built one on shadow, so no journal outside a test held one. Shadow's first session under that release writes them, so the window to correct a field of those kinds by rewriting its committed entry closes then. A pin back past that release halts on any such entry, which [Rule 6: a rollback is a pin to an earlier digest](07-deployment.md#rule-6-a-rollback-is-a-pin-to-an-earlier-digest) lists. The release of [#351](https://github.com/l3a0/ithildin-runtime/issues/351) breaks the rule above for `clear` and `stop_cleared` on purpose, since its own tool writes the new form at once. So once the journal holds a `clear`, `stop_cleared`, `switch_pull`, `switch_clear`, `strategy_off` or `strategy_on` the tool wrote, since no release before it reads any of the six, no rollback, a revert of that release's pull request included, may go past that release, and rule 6 lists it too. `by` is the ARN the writing tool read from STS, not an identity the store checked. The record a reader could trust for who wrote is CloudTrail's data events on the bucket, which [How a false name in an entry is caught](../what-a-person-runs.md#how-a-false-name-in-an-entry-is-caught) names and nothing builds yet. Which credential may write which kind is [#11](https://github.com/l3a0/ithildin-runtime/issues/11)'s. `pause` is the other exception, read and written first by the release that first runs a worker in an environment, so no journal a worker wrote before it can hold one, and that rule lists it too. The release of [PR #896](https://github.com/l3a0/ithildin-runtime/pull/896) is the first that lets a `clear` end a `disputed_fill`, and its tool can write that `clear` at once. So once the journal holds a `disputed_fill`, no rollback goes past that release, as rule 6 says.

##### The two records of a sample

A registered sample is a paper run whose hypothesis is committed in writing before it opens. The journal's `sample_opened` and `sample_ended` are the record of one. The promotion job has to know whether a sample is open, because each release paper takes then owes the sample a replay, and its role reads no journal. So each sample also has two blobs beside the journal, `opened.json` and `ended.json`, which `core/samples.py` defines and reads. Each is created once and never rewritten.

**Table:** What each state of a sample's records reads as

| What storage holds | It reads as |
| --- | --- |
| No record | No sample |
| `opened.json` alone | Open |
| Both, naming one registration by its SHA-256 | Ended, or withdrawn where the second record says the sample never opened |
| Either one that cannot be read, or that names another account or registration | Open |
| `ended.json` alone, a file of another name, or a folder whose name is no registration's | Open |
| A listing that fails | Open |

No state holds a release from paper. The promotion records a replay owed for every state that reads as open. Where the state is any but `opened.json` alone, which is what an open sample looks like, the run that gives paper the release also reports `read-failed`, which pages.

The order of the writes makes each halfway state read as open.

1. **An opening** writes `opened.json` first and its journal entry second. A command that dies between the two leaves the sample open to the promotion job, and running it again finishes it until the run of the session it names is due to start, at 09:00 New York time. After that no opening is journaled, because the session would count from the middle. Once that session has closed, `ithildin sample withdraw` stores a withdrawal at `ended.json`, which says the sample never opened and names the last journal entry read to show that. It refuses while the journal holds the opening. Until it runs, each release owes that sample a replay.
2. **An end** writes its journal entry first and `ended.json` second, which names the entry. A supervisor that dies between the two leaves the sample open to the promotion job until it finishes the record.

The bucket's policy refuses every principal, the owner's included, a rewrite or a delete of either blob. The price is that a wrong record stays. The journal's entries stay the record a sample is judged by.

##### What holds a kind still

1. **A kind's fields never change**, and neither do those of a `core` type inside it, an enumeration's members or a check its constructor makes, because any of them can make every old entry unreadable. The bounds below, the checks on an entry and the stamp's own rules run on every old entry too, so each may be loosened, and none is tightened where a stored entry would then fail it, because that halts every journal holding one. [PR #921](https://github.com/l3a0/ithildin-runtime/pull/921) tightened the check on a `verdict`'s `close_entry`, which every earlier release wrote as `None`, so it refuses no stored entry. A changed shape is a new kind under a new name, and every kind ever written stays readable. Until the first journal outside a test is opened, a change rewrites that kind's committed entry instead. `tests/fixtures/orders` holds a committed journal of every kind.
2. **A body of an unknown kind, or whose fields are not its kind's, halts** with the entry's number and the kind. Skipping one would build a book on part of the record.
3. **Bounds hold what an entry keeps.** `raw` has at most 65,536 bytes. A longer answer keeps its first part with `cut` true, and the order path journals one to a submit as `in_doubt`. A broker's order id or fill id is one to 128 letters, digits, `:`, `_` and `-`. A `fill`'s price is above zero and its shares are not zero, and neither are a planned order's. A `disputed_fill` moves nothing, so it keeps the price and the shares that came, such as a fill sent again for zero shares, and so does an `unmatched_fill`. A record's id follows the rule for a broker's id. An `outside_record` moves some cash, is a fee, debit interest or a dividend, and names an instrument only by a name. A blob is named by a key and a SHA-256 of 64 lower case hex digits, and a `verdict`'s caps are not empty, because an entry that names nothing can never be run again or repaired. A `pause` names its strategies and its boots sorted with none twice, its start in UTC, and either the boots of lost machines or the run's end, never both.

##### What the writer is for

The `writer` is 32 lower case hex characters, drawn afresh at each process start in every mode, for each `Journal` that records. It names no host, path, user or account. So two processes, and two `Journal`s of one process, never build the same bytes. Without it, two under the history clock did, and both held one `sending` entry's acknowledgement and called the broker. Test 1 alone passes fixed ones, one for each `Journal`, because it compares bytes. The test that compares two instances byte for byte leaves the `writer` out and computes the hashes again around it, as [How a component learns of a change](../design.md#how-a-component-learns-of-a-change) says.

##### How a retry is recognised

A writer builds an entry once and resends the same bytes on a retry, so a live process recognises its own earlier attempt by hash. A process that restarted builds new bytes, so before it appends it checks the field that names the step against the journal instead.

**Table:** The field a restarted writer checks against the journal before it appends, by kind of entry

| Kind of entry | The field it checks |
| --- | --- |
| `opening` | The entry's number, since an account's entry 1 is its only one |
| `read` | The stored file's key and SHA-256 |
| `decision` | The decision time |
| `close` | The strategy and the decision time together, since the fold refuses a second one for the pair |
| `intent`, `verdict`, `abandoned`, `sending`, `ack`, `rejected`, `in_doubt`, `expired` and `lost` | The client order id, with the state the view shows the order in |
| `cancel` | The client order id, the broker's order id and the attempt, the count of the order's `cancel` entries with this one, with the state the view shows the order in. A restarted writer sends no cancel of an order already `CancelSent`, so it never sends a second cancel of an order whose cancel is pending. The one exception is the kill switch's repeat of a cancel whose answer was lost, sent in the same call once its lookup shows the order working, whose `cause` names that lookup's `read` and which the fold takes only after an answer to the cancel before it. A cancel after a refusal is a new attempt, which only the kill switch's pass sends today, within the limit of 3 cancels an order in one pull of [Rule 10](../design.md#rule-10-the-kill-switch-is-a-blob), and its `cause` names the pull's read of the broker's open orders, or the journal's newest entry where none stands, chosen on the view read under the lease. A `cancel` entry with no journaled answer is a cancel whose answer is lost, so a restarted writer looks it up before any new cancel, as rule 6 of [Faults are expected](../design.md#faults-are-expected-and-the-platform-checks-itself-while-it-runs) says. A cancel of a row the journal holds no open order for is a `row_cancel`, keyed by the broker's id. The fold refuses a `cancel` while a `row_cancel` of its broker id is pending |
| `row_cancel` | The broker's order id and the attempt, the count of its `row_cancel` entries with this one, and the `read` it names. The pass sends one again after a refusal, up to the pull's 3 cancels of the order, counted with its cancels by client order id and ruled on the journal read under the lease, so a restarted writer or a second instance sends no more, and none while an earlier `row_cancel` of the id has no answer that settles or refuses it, on any pull, which the fold refuses |
| `row_cancel_answer` | `answers`, the number of the `row_cancel` it answers. A repeated `settled` or `refused` answer is kept by the first one's number and changes nothing, and an `open` answer changes nothing the fold holds |
| `cancelled`, `cancel_refused` and `cancel_answer` | The client order id and `answers`, the number of the `cancel` entry it answers, with the state the view shows the order in. A `cancelled` of an order already `Cancelled` is the same answer read twice, and moves no order. A `cancel_answer` that a `CancelSent` order's lookup halts on is checked against the whole of each `cancel_answer` the order holds after the same cancel, so it is skipped only where one has the same bytes and `received_at`, and a later lookup's answer is journaled beside it, as step 7 of [What recover does, step by step](06-runtime.md#what-recover-does-step-by-step) says |
| `fill` | The broker's fill id, with a repeat of the same content skipped and a differing one journaled as `disputed_fill`, after which the book halts until a `clear` of that entry is released |
| `disputed_fill` | The broker's fill id with its order, instrument, shares, price and time |
| `outside_fill` | The broker's fill id of each fill it names. The fold refuses an entry that names a fill already in a book, so a second one is never stored |
| `outside_order` | The broker's order id |
| `unmatched_fill` and `unmatched_order` | The broker's fill or order id, with a repeat of the same content skipped and a differing one kept beside it |
| `stop_fired` and `stop_stored` | The firing's id, and the standing firing, since at most one stands and it has one `stop_stored` |
| `takeover` | The lease's count the take wrote, which no other take writes. A restarted writer holds no lease and takes it again, so it journals a takeover of its own |
| `outside_record` and `unmatched_record` | The broker's own record id, with a repeat of the same content skipped and a differing one kept as unmatched |
| `pause` | The deployment and the run, with the boot names it covers or whether it covers the run's end, so a stop a pause already covers is not paused again |
| `sort` and `sort_done` | The off switch's or halt's id |
| `override` | The override blob's SHA-256 |
| `clear` | The halt's id with the release hash, counting only a valid release as already done |
| `suite` | The run's start, since the fold refuses a second run of one start. A restarted run starts afresh, and refuses while the earlier one has no `suite_end` |
| `suite_end` | `run`, the number of the `suite` entry it ends. A repeat changes nothing the fold holds |
| A halt's own entry, such as `hold` | The firing's id, so a firing the view's `holds` names is not journaled again |
| `switch_pull_named` | The version, the name and the pull's random value together, `(switch, pulled_at, name, nonce)`, since two pulls under one name can read back the same version |
| `switch_clear_named` | The version and the name together, `(switch, pulled_at, name)` |
| `breaker_release` | The breaker, the session and the count together, `(breaker, deployment, run, count)`, which the writer works out from the view its entry lands on. A retry after a record that failed takes as its own only an entry equal to it in every field and written by its own journal's writer. The view keeps a second entry of one key too. Every entry counts as a release, and a second entry of one key pages once, as `execution/breaker.py` says |
| `sample_opened` | The registration, since the fold refuses a second opening of one |
| `sample_ended` | `opened`, the number of the opening it ends. A repeat changes nothing the fold holds |

A pull writes a new version on every run, even over a switch already pulled, so each run journals a `switch_pull_named` of its own, and only that run's own retries find it by the key above.

#### Where each blob is stored

Every key below sits in its environment's bucket, as [Four environments](07-deployment.md#four-environments) says. Deployments and accounts appear by the alias the release's table gives them, never by a broker's account number.

A create-only write that S3 refuses, whose stored SHA-256 differs from the writer's, alarms, as [Every alarm and its drill](../halts-and-drills.md#every-alarm-and-its-drill) lists. Recover's caps, book and valuation are the exception: a second attempt goes on from the one that stands, with no alarm, and halts where it differs from what that attempt may differ by, as [What a second attempt goes on from](06-runtime.md#what-a-second-attempt-goes-on-from) says. For a capturing stage, data's snapshot and execution's recover stage, the differing capture is also stored at the next attempt number, by `core`'s key builder for that row, and named in the decision result, so a second read of a source that may not come again is kept rather than discarded.

**Table:** The key each store writes under

| Store | Key |
| --- | --- |
| A run's plan, which only the supervisor's role may create. Its format is 2 for a run on the image's strategies, and 3 for one on a strategy bundle, which adds the bundle's SHA-256 as `bundle` | `runs/<deployment>/<run>/plan.json` |
| The session-start comparison's result, holding the sequence number and hash it compared | `runs/<deployment>/<run>/comparison.json` |
| A halt of the run, such as the supervisor's on an order in doubt or a cancel unsettled past its deadline, and the run's stop | `runs/<deployment>/<run>/halt.json`, `runs/<deployment>/<run>/stop.json` |
| The faults a drill hands shadow's simulated broker for one run, which the owner writes and execution reads at each build of the broker, as [Drill the late cancel under a pulled switch](../what-a-person-runs.md#drill-the-late-cancel-under-a-pulled-switch), [Drill the day order's window on shadow](../what-a-person-runs.md#drill-the-day-orders-window-on-shadow), [Drill the sync thread's alarm on shadow](../what-a-person-runs.md#drill-the-sync-threads-alarm-on-shadow) and [Drill an order given up as lost on shadow](../what-a-person-runs.md#drill-an-order-given-up-as-lost-on-shadow) say | `runs/<deployment>/<run>/drills/faults.json` |
| The move flag a drill plants in shadow's data at one decision of a run, which the owner writes and data reads at each decision, as [Drill the move flag on shadow](../what-a-person-runs.md#drill-the-move-flag-on-shadow) says | `runs/<deployment>/<run>/drills/move.json` |
| A component's restart cap record, which the host's failure handler alone creates, under the VM's own role, beside the run's halt | `runs/<deployment>/<run>/caps/<component>.json` |
| A person's lifting of a run's halt, a `RunUnhalt` written before anything is removed, and a `RunUnhaltDone` once the run is watched again | `runs/<deployment>/<run>/unhalts/<UTC time>.json` and `runs/<deployment>/<run>/unhalts/<UTC time>.done.json` |
| A supervisor's start record, one per start of the supervisor on a boot of its machine whose hold finished | `runs/<deployment>/<run>/starts/<boot>/<count>.json`, with the count padded to six digits |
| An execution start's record, an `ExecutionStart`, naming its count of restarts, whether it came up halted and how long it took from the unit's start to serving the kill switch | `runs/<deployment>/<run>/execution/instances/<container>/starts/<UTC time>.json` |
| Execution's record of one run of the check for a lone leg, a `LoneLegRun`, naming the journal entry it read through and how many pairs were lone past their written time | `runs/<deployment>/<run>/execution/lone-legs/<UTC time>.json` |
| The supervisor's record of one run of the outcome match and the retiring check, which only its role may create | `runs/<deployment>/<run>/match/<UTC time>.json` |
| A stage's decision result, which holds its halt when it has one | `runs/<deployment>/<run>/<decision>/<stage>/result.json` |
| A stage's output file, including data's snapshot, alpha's forecast and its signal records, risk's constraints, portfolio construction's target and the record of how it was sized, and monitoring's report | `runs/<deployment>/<run>/<decision>/<stage>/<name>.json` |
| The broker's account as recover read it, an `AccountRead`, the recover stage's capture | `runs/<deployment>/<run>/<decision>/execution/recover/account.json` |
| The account's settings as recover read them, an `AccountSettings`, its configuration, its whitelist of withdrawal addresses unless paper's caps leave it unread and its crypto status, an output of each decision's recover stage from format 3 on, and of the read after the close. Only execution's and monitoring's roles may read it | `runs/<deployment>/<run>/<decision>/execution/recover/settings.json`, `runs/<deployment>/<run>/<decision>/execution/close/settings.json` |
| The account's `Valuation`, an output of each decision's recover stage | `runs/<deployment>/<run>/<decision>/execution/recover/valuation.json` |
| The reconciled `Book`, and the `HardCaps` as recover parsed them, which the risk and portfolio stages read, two outputs of each decision's recover stage. The caps file's header names the owner's blob by its key and SHA-256 | `runs/<deployment>/<run>/<decision>/execution/recover/book.json`, `runs/<deployment>/<run>/<decision>/execution/recover/caps.json` |
| Each strategy's `Holdings`, where a strategy of the run asks for them, an output of each decision's recover stage that the strategy's alpha stage reads, which [#993](https://github.com/l3a0/ithildin-runtime/issues/993) builds | `runs/<deployment>/<run>/<decision>/execution/recover/holdings.json` |
| The broker's account as the read after the close read it, an `AccountRead`, that stage's capture, and the file naming each order of the session as settled or still open, an `AfterClose` | `runs/<deployment>/<run>/<decision>/execution/close/account.json` and `.../execution/close/after_close.json`, at a session's last decision only |
| A send stage's broker read, an output file of the send stage, one for each attempt | `runs/<deployment>/<run>/<decision>/execution/send/broker-read-<n>.json` |
| A capturing stage's later capture that differs from its first | `runs/<deployment>/<run>/<decision>/<stage>/<name>.attempt-<n>.json`, with `n` counting from 2 |
| A takeover's broker order list, a capture named by the journaled `takeover` entry, or, where it did not come whole, by a `read` entry under `execution/unjudged`, or, where its own entry was not journaled, by that halt's reason and alarm alone: a `TakeoverRead` of `execution/lease.py` at format 1, holding the account, the handler and release of the take, the lease's count it wrote, the `since` it was read from, when it was asked for and the `OrdersRead` | `runs/<deployment>/<run>/execution/takeovers/<UTC time>.json`, under the run of the order the take was for, or, for the kill switch's cancel by the broker's id, under the pass's own run, since the row is no order a decision planned. A later list at a time whose key another list holds, as on a backtest's clock, which reads one time for a whole decision, is at `<UTC time>.attempt-<n>.json`, with `n` counting from 2 |
| A broker's answer that recover stores before it is judged, an `OrderLookup` stored afresh on each attempt and named by a `read` entry: about an order in doubt, the order list that maps it or the lookup by the broker's id, and the sync's lookup by the broker's id of an order the broker no longer lists, whose cancel is unsettled or not, or of a broker's id whose `row_cancel` is pending | `runs/<deployment>/<run>/<decision>/execution/recover/lookup-<n>.json` |
| A lookup the send stage makes, of an order it sent and has no answer for, every 30 seconds for at most 2 minutes, of a partner in doubt it settles, of an order whose cancel is unsettled, or, in its sync, of an order the broker no longer lists or of a broker's id whose `row_cancel` is pending, an `OrderLookup` stored afresh before it is judged and named by a `read` entry | `runs/<deployment>/<run>/<decision>/execution/send/lookup-<n>.json` |
| The kill switch pass's read of the broker's open orders, an `OrdersRead` of format 1 stored on each pass under the decision its broker is built for, and named by a `read` entry | `runs/<deployment>/<run>/<decision>/execution/switch/<pull>/<pass time>-orders-<n>.json`, where the pull is its stored time and a short hash of its tag, so each pass of each pull has keys of its own, outside a backtest, whose clock reads one time for a decision |
| A lookup the kill switch's pass makes, of an order whose cancel is unsettled or of a broker's id whose `row_cancel` is pending, an `OrderLookup` stored afresh before it is judged and named by a `read` entry | `runs/<deployment>/<run>/<decision>/execution/switch/<pull>/<pass time>-lookup-<n>.json` |
| A step's record of a contract-suite run: what the step found, as JSON with `step`, `at` and `said`, and on the `end` record the exit code as `code` | `runs/<deployment>/<run>/<run start>/execution/suite/<nn>-<step>.json`, under the session's run, numbered from `01` in the order the run took its steps |
| A lookup a contract-suite run makes of its own order, an `OrderLookup` stored as it came | `runs/<deployment>/<run>/<run start>/execution/suite/lookup-<n>.json` |
| A read of the broker's clock the send stage makes right before an order's broker call, a `ClockRead` stored before it is judged and listed in the stage's result, one for each pass that reads it | `runs/<deployment>/<run>/<decision>/execution/send/clock-<order>-<n>.json` |
| A read of the broker's clock a contract-suite run makes right before its order's broker call, a `ClockRead` stored as it came, `<n>` counted across the run | `runs/<deployment>/<run>/<run start>/execution/suite/clock-<order>-<n>.json` |
| A lookup execution's start makes of an order or a cancel by the broker's id an earlier session left unsettled, an `OrderLookup` stored afresh before it is judged and named by a `read` entry, under the decision its broker is built for and in a file named by the start's own time, so two instances that start together store at keys of their own, unless their clocks read the same microsecond, which [#557](https://github.com/l3a0/ithildin-runtime/issues/557) covers | `runs/<deployment>/<run>/<decision>/execution/start/<start time>-lookup-<n>.json` |
| Data's claim on a decision, holding a format and a token drawn for the call that wrote it, so one data instance alone reads the decision and the others stand by, as [How a component learns of a change](../design.md#how-a-component-learns-of-a-change) says | `runs/<deployment>/<run>/<decision>/data/claim.json` |
| The sealed rows of each quote a provisional snapshot used, a `SealedRows` that data's command stores beside the snapshot once marketlake has sealed the day. A later answer of marketlake's that differs from the newest record lands at the next attempt, counting from 2, and never over one | `runs/<deployment>/<run>/<decision>/data/sealed.json`, then `sealed.attempt-<n>.json` |
| Execution's claim on the read after the close at a session's last decision, of the same form as data's, so one execution instance alone reads the account and the others stand by | `runs/<deployment>/<run>/<decision>/execution/close/claim.json` |
| The sync thread's read of the broker between decisions, an `AccountRead` stored afresh only where it would journal something, before a `read` entry names it, under the newest decision whose time has passed and in a file named by the pass's own time, so the replay counts none of it as the decision's own | `runs/<deployment>/<run>/<decision>/execution/sync/<pass time>-account-<n>.json` |
| A lookup the sync thread's pass makes of an order the broker no longer lists, an `OrderLookup` stored afresh before it is judged and named by a `read` entry, in a file named by the pass's own time | `runs/<deployment>/<run>/<decision>/execution/sync/<pass time>-lookup-<n>.json` |
| A send stage's claim, naming its process's writer, a token of the call that wrote it, and the runner that call ran in: its VM, boot, container, systemd invocation and restart count, all empty unless the process knew every one of them | `runs/<deployment>/<run>/<decision>/execution/send/claim.json` |
| The halt an execution instance stored while it waited on another's claim on a send, which names each blob that process holds that S3 has not stored, such as a fired loss stop's, so the run's stop waits for each, as [Who stores the stop, and when](../design.md#who-stores-the-stop-and-when) says. It is a decision result, written only where that instance's read of the day's loss halted while it held such a blob | `runs/<deployment>/<run>/<decision>/execution/send/wait-halt.json` |
| A journal entry | `journal/<account>/<seq>.json`, with `seq` padded to twelve digits |
| A journal checkpoint: the stored bytes of 500 journal entries in a row, one entry a line, ending with entry `<seq>`, which is a multiple of 500 | `journal/<account>/checkpoints/<seq>.json`, with `seq` padded to twelve digits |
| A snapshot of the folded journal, derived | `accounts/<account>/books/<seq>.json`, with `seq` padded to twelve digits |
| The simulated account, one blob for each call that changed it, written before the call returns | `sim/<account>/<call>.json`, with the call padded to twelve digits |
| The plan's lease, holding the run's status | `leases/plans/<deployment>/<run>.json` |
| The account's lease | `leases/accounts/<account>.json` |
| The kill switch | `accounts/<account>/switch.json` |
| A fired loss stop, which holds until a person clears it | `accounts/<account>/stop.json` |
| A halt that names the account and outlives a session, such as the one an absent lease stores. A cancel unsettled past its deadline stores none here: it halts the run, and the next session's start holds every strategy | `accounts/<account>/halts/<component>-<cause>-<timestamp>-<count>.json` |
| A strategy's off switch | `accounts/<account>/strategies/<strategy>/off.json` |
| A strategy halt the platform raises, by this doc's proposal for [#33](https://github.com/l3a0/ithildin-runtime/issues/33) | `accounts/<account>/strategies/<strategy>/halts/<component>-<cause>-<timestamp>-<count>.json` |
| The hard caps, as the owner writes them | `accounts/<account>/caps.json` |
| An override | `accounts/<account>/overrides/<sha256>.json` |
| A live release | `accounts/<account>/releases/<sha256>.json` |
| An owner's record confirming a fill the platform did not send, on every account. It holds `account`, `entries`, `strategy` and `source`, and a release's blob holds `account` and `firing`, so neither passes as the other unless the owner writes one that holds the members of both | `accounts/<account>/releases/<sha256>.json` |
| A load page's claim and its sent record, which outlive every run and release, one for each load parameter and level in the environment, such as `load/portfolios-8/` at the rewrite's planning level and `load/vm_group_deployments-2/` for a VM group's second deployment | `load/<parameter>-<level>/claim.json`, `load/<parameter>-<level>/sent.json` |
| Monitoring's claim on a flag's page and its sent record, which outlive every run | `flags/<deployment>/<instrument>/<session>-<field>-<rule>/claim.json`, `.../sent.json` |
| Monitoring's claim on the page of a wrong journal checkpoint, `checkpoint-<seq>`, of one the journal ends before, `checkpoint-<seq>-past-the-end`, or of an entry the journal lost or changed, `entry-<seq>`, and its sent record, which outlive every run, so each pages once | `flags/<deployment>/journal.<account>/<page>/claim.json`, `.../sent.json` |
| Monitoring's claim on each other page of a run and its sent record | `runs/<deployment>/<run>/monitoring/pages/<page>/claim.json`, `.../sent.json` |
| Paper's overnight replay of a sample's sessions under a new release, by the sample's first run. The first holds one session's result, the second a result that could not be read and is run again, the third says the release changed an order, and the fourth that it settles the sample through that session. Where the environment runs a strategy bundle, `<digest>` is the digest, a hyphen and the bundle's SHA-256 | `runs/<deployment>/<run>/monitoring/replays/<registration>/<digest>/<session>.json`, `.../<digest>/unread/<night>/<session>.json`, `.../differs/<digest>.json`, `.../settled/<session>/<digest>.json` |
| Monitoring's record of a ping-only entry of the plan, which the run's stop waits for | `runs/<deployment>/<run>/monitoring/pings/<decision>.json`, with the entry's time in the decision's form |
| Monitoring's record of each ping it sent or withheld, and the supervisor's heartbeat | `heartbeats/<deployment>/monitoring/<UTC time>.json`, `heartbeats/<deployment>/supervisor/<UTC time>.json` |
| A heartbeat | `heartbeats/<deployment>/<writer>/<UTC time>.json` |
| Log lines the log store refused, one object a batch, named by the UTC time of its oldest line and eight random hex digits. It is empty once its lines are sent | `heartbeats/<deployment>/shipper/<UTC time>-<random>.jsonl` |
| A restart record | `restarts/<deployment>/<run>/<worker>/<boot>/<count>.json`, with the count padded to six digits |
| The release pin, deploy records, block records, promotion records and pin changes | `release/pin.json`, `release/deploys/<digest>.json`, `release/blocked/<digest>.json`, `release/promotions/<digest>.json`, `release/changes/<UTC time>.json`. A block names the `digest` blocked, the one that `replaced_by` it, and `at`, `by` and `why`. A pin change is written before the pin and names the `digest` a person asked the pin to move to, the one it `replaced`, the same three, and in `replay_owed` each registered sample that was open, which the digest owes a replay |
| The strategies' pin and the strategy bundles | `release/bundle.json` holds one field, `strategies`, which is `image` or a bundle's SHA-256. `release/bundles/<sha256>` is a bundle, written once. A change of this pin is recorded under `release/changes/` too, as the `digest` running then, the new `strategies`, the `replaced_strategies`, and `at`, `by` and `why`. `ithildin bundle set` writes all three, and the host reads the pin and the bundle |
| A registered sample's two records | `accounts/<account>/samples/<registration>/opened.json`, `accounts/<account>/samples/<registration>/ended.json` |
| A drill's record, which `ithildin drill record` writes create-only, one for each run of a drill. Its format is 1, and 2 where the session ran a strategy bundle, which it then names | `drills/<drill>/<UTC time>.json` |

#### What each part of a key stands for

**Table:** What each part of a key stands for

| Part | What it stands for |
| --- | --- |
| `<run>` | The session date in shadow, paper and live, and the span's first and last session dates, as `2006-04-26_2012-04-09`, in a backtest, built by one function in `core` |
| `<decision>` | The decision's UTC time in the compact form `20261102T204000Z`, so it sorts in order |
| `<timestamp>` | A halt firing's UTC second in the compact form `20261105T204100Z`, so a halt's key sorts in order |
| `<UTC time>` | A UTC time to the microsecond, in the compact form `20261102T204001.123456Z`, so it sorts in order |
| `<boot>` | The boot id of the VM that wrote the record, so a replacement VM whose restart count starts again never meets an earlier record's key |
| `<seq>` | The journal entry's sequence number. Every key that carries it pads it to twelve digits, the journal entry's own key, a checkpoint's and a snapshot's, so a listing sorts them in order. Twelve digits of sequence number cover a million million entries, which at thirty entries a minute around the clock last tens of thousands of years |

`core`'s key builders refuse a part that would make two rows' keys the same, such as a `-` inside a halt key's component or cause, or an output named `result`, `claim`, `broker-read-<n>`, `lookup-<n>`, `clock-<order>-<n>` or like an attempt.

A halt's id is the key of the result that holds it, `<deployment>/<run>/<decision>/<stage>`, or `<deployment>/<run>/<decision>/execution/send/wait-halt` for the halt an instance waiting on another's send stores, for a halt held in a folder its name, `<strategy>/<name>` for a strategy's, and for an entry the journal keeps as unmatched or as a fill in dispute its entry number, as [What a person runs](../what-a-person-runs.md#the-commands-that-read) lists. The prefixes are the ones the grants of [The runtime's credential does only what the rules need](07-deployment.md#rule-5-the-runtimes-credential-does-only-what-the-rules-need) and the bucket's lifecycle name, with `release/` read by each VM's role for its own pin, as [Four environments](07-deployment.md#four-environments) says.
