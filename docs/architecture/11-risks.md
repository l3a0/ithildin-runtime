# Architecture, section 11: Risks and technical debt

This page is section 11 of [the architecture](00-README.md), in the order of the arc42 template. It answers which prices the design accepts, so a reader can review them together.

Every choice that carries a cost names it where the choice is made, as a sentence that starts "The price". This page lists each section that holds one, by page, and states none of them again, so the price is read where it is decided. `tests/test_risks_page.py` fails when a section of an architecture page, design.md, what-a-person-runs.md or halts-and-drills.md holds a sentence starting "The price is", "The price of" or "The price has" and is not listed here. [Proposals awaiting a ruling](09-decisions.md#proposals-awaiting-a-ruling) also gives the price of each open proposal in its own column.

## Prices in Introduction and goals

- [How the model knows which unit it holds](01-introduction-and-goals.md#how-the-model-knows-which-unit-it-holds)
- [Which price a decision reads](01-introduction-and-goals.md#which-price-a-decision-reads)

## Prices in Context and scope

- [Why no decision waits for a listing to fill](03-context-and-scope.md#why-no-decision-waits-for-a-listing-to-fill)
- [Why every read cuts 15 seconds before its decision](03-context-and-scope.md#why-every-read-cuts-15-seconds-before-its-decision), whose figures are exploratory
- [Which decisions read the sealed day](03-context-and-scope.md#which-decisions-read-the-sealed-day)
- [What a replay cannot show](03-context-and-scope.md#what-a-replay-cannot-show)
- [Which stamp dates a quote](03-context-and-scope.md#which-stamp-dates-a-quote)
- [What measuring the clock costs](03-context-and-scope.md#what-measuring-the-clock-costs)

## Prices in Building blocks

- [What fills, and when](05-building-blocks.md#what-fills-and-when)
- [How a confirmed fill enters the book](05-building-blocks.md#how-a-confirmed-fill-enters-the-book)
- [What each call returns, and what is journaled first](05-building-blocks.md#what-each-call-returns-and-what-is-journaled-first)
- [Package layout and the import rule](05-building-blocks.md#package-layout-and-the-import-rule)
- [How the shares are split](05-building-blocks.md#how-the-shares-are-split)
- [Which bucket a request draws on](05-building-blocks.md#which-bucket-a-request-draws-on)
- [How long a pass takes](05-building-blocks.md#how-long-a-pass-takes)
- [Where the limits come from](05-building-blocks.md#where-the-limits-come-from)
- [How the stress move is measured](05-building-blocks.md#how-the-stress-move-is-measured)
- [How the caps are held to the stress move's record](05-building-blocks.md#how-the-caps-are-held-to-the-stress-moves-record)
- [What the risk stage reads and stores](05-building-blocks.md#what-the-risk-stage-reads-and-stores)
- [An empty journal is never a flat book](05-building-blocks.md#an-empty-journal-is-never-a-flat-book)
- [Where the figures come from](05-building-blocks.md#where-the-figures-come-from)
- [A strategy's daily result comes from one function](05-building-blocks.md#a-strategys-daily-result-comes-from-one-function)
- [How a target is sized](05-building-blocks.md#how-a-target-is-sized)

## Prices in Runtime

- [When a pass of the sync thread runs](06-runtime.md#when-a-pass-runs)
- [What one pass of the sync thread does](06-runtime.md#what-one-pass-does)
- [After the sweep, on shadow](06-runtime.md#after-the-sweep-on-shadow)
- [What a missing daily report pages](06-runtime.md#what-a-missing-daily-report-pages)
- [The comparison with a replay of the same day](06-runtime.md#the-comparison-with-a-replay-of-the-same-day)
- [When a request leaves flight](06-runtime.md#when-a-request-leaves-flight)
- [When the session's valuation is built](06-runtime.md#when-the-sessions-valuation-is-built)
- [When the match cannot run](06-runtime.md#when-the-match-cannot-run)
- [How the day's loss is measured](06-runtime.md#how-the-days-loss-is-measured)
- [How a firing is written](06-runtime.md#how-a-firing-is-written)
- [A rerun reads the decision's own loss](06-runtime.md#a-rerun-reads-the-decisions-own-loss)
- [Which firings still hold a close](06-runtime.md#which-firings-still-hold-a-close)
- [How an order leaves `InDoubt`](06-runtime.md#how-an-order-leaves-indoubt)
- [An order the broker once showed is never given up](06-runtime.md#an-order-the-broker-once-showed-is-never-given-up)

## Prices in Deployment

- [How execution holds the key, and the drill that tries every route to it](07-deployment.md#how-execution-holds-the-key-and-the-drill-that-tries-every-route-to-it)
- [What guards the key inside each environment's account](07-deployment.md#what-guards-the-key-inside-each-environments-account)
- [What the separate accounts cost](07-deployment.md#what-the-separate-accounts-cost)
- [What the containers cost](07-deployment.md#what-the-containers-cost)
- [How a pin back is checked and written](07-deployment.md#how-a-pin-back-is-checked-and-written)
- [What a container's restart switch refuses](07-deployment.md#what-a-containers-restart-switch-refuses)
- [Where the VM's image comes from](07-deployment.md#where-the-vms-image-comes-from)
- [Where the host's files come from](07-deployment.md#where-the-hosts-files-come-from)
- [What each option costs](07-deployment.md#what-each-option-costs), for why the host's files ship in the release's image
- [When a session counts as open](07-deployment.md#when-a-session-counts-as-open)
- [How often each kind of drill runs](07-deployment.md#how-often-each-kind-of-drill-runs)
- [How long the bound is](07-deployment.md#how-long-the-bound-is)
- [Which job holds which permission](07-deployment.md#which-job-holds-which-permission)
- [How many VMs a refresh replaces at a time](07-deployment.md#how-many-vms-a-refresh-replaces-at-a-time)
- [The rules that keep the environments apart](07-deployment.md#the-rules-that-keep-the-environments-apart)
- [What rolls back a VM image that fails after its refresh](07-deployment.md#what-rolls-back-a-vm-image-that-fails-after-its-refresh)
- [Which other marketlake files the mirror holds](07-deployment.md#which-other-marketlake-files-the-mirror-holds)
- [What else the build pins and keeps out](07-deployment.md#what-else-the-build-pins-and-keeps-out)
- [What says the marketlake pin is due a raise](07-deployment.md#what-says-the-marketlake-pin-is-due-a-raise)
- [The price of four environments](07-deployment.md#the-price-of-four-environments)
- [What the session-ready check catches](07-deployment.md#what-the-session-ready-check-catches)
- [What reaching a component's restart cap does](07-deployment.md#what-reaching-a-components-restart-cap-does)
- [What stops the units after the run's end](07-deployment.md#what-stops-the-units-after-the-runs-end)

## Prices in Crosscutting concepts

- [Run records](08-crosscutting-concepts.md#run-records)
- [The security master](08-crosscutting-concepts.md#the-security-master)
- [Who writes and reads a blob](08-crosscutting-concepts.md#who-writes-and-reads-a-blob)
- [How a computed value is rounded](08-crosscutting-concepts.md#how-a-computed-value-is-rounded)
- [The stress move's record](08-crosscutting-concepts.md#the-stress-moves-record)
- [The ranges of a broker's records](08-crosscutting-concepts.md#the-ranges-of-a-brokers-records)
- [The simulated broker's account](08-crosscutting-concepts.md#the-simulated-brokers-account)
- [How a log is read from its start](08-crosscutting-concepts.md#how-a-log-is-read-from-its-start)

## Prices in Quality requirements

- [How CI runs them](10-quality.md#how-ci-runs-them)

## Prices in what a person runs

- [Where an alarm's reason is read](../what-a-person-runs.md#where-an-alarms-reason-is-read)
- [Write a row of the record of splits](../what-a-person-runs.md#write-a-row-of-the-record-of-splits)
- [What all of this costs](../what-a-person-runs.md#what-all-of-this-costs)
- [Set the dead-man check's schedule](../what-a-person-runs.md#set-the-dead-man-checks-schedule)
- [Where these steps run](../what-a-person-runs.md#where-these-steps-run)
- [A policy put in place during one of paper's sessions](../what-a-person-runs.md#a-policy-put-in-place-during-one-of-papers-sessions)
- [Drill the dead-man check on shadow](../what-a-person-runs.md#drill-the-dead-man-check-on-shadow)
- [When to run the lost order's drill](../what-a-person-runs.md#when-to-run-the-lost-orders-drill)

## Prices in halts-and-drills.md

- [How a sort runs](../halts-and-drills.md#how-a-sort-runs)
- [How a drill counts toward a gate](../halts-and-drills.md#how-a-drill-counts-toward-a-gate)
- [Which shadow record carries each page's path](../halts-and-drills.md#which-shadow-record-carries-each-pages-path)

## Prices in design.md

- [Design for 10x, plan the rewrite before 100x, build at 1x](../design.md#design-for-10x-plan-the-rewrite-before-100x-build-at-1x)
- [One runtime](../design.md#one-runtime)
- [Rule 2: two kinds of stage, declared in one place](../design.md#rule-2-two-kinds-of-stage-declared-in-one-place)
- [Rule 7: how a run stops](../design.md#rule-7-how-a-run-stops)
- [Rule 7: monitoring tells the owner once](../design.md#rule-7-monitoring-tells-the-owner-once)
- [Rule 9, fourth item: what is checked right before a broker call](../design.md#rule-9-fourth-item-what-is-checked-right-before-a-broker-call)
- [Rule 9, fifth item: who takes over a dead send stage](../design.md#rule-9-fifth-item-who-takes-over-a-dead-send-stage)
- [Rule 9: what may go out while a limit is past](../design.md#rule-9-what-may-go-out-while-a-limit-is-past)
- [Rule 9: what a lease is and when it is held](../design.md#rule-9-what-a-lease-is-and-when-it-is-held)
- [Rule 9: who may send, the account's lease](../design.md#rule-9-who-may-send-the-accounts-lease)
- [Rule 9: who takes over a lease](../design.md#rule-9-who-takes-over-a-lease)
- [Rule 10: the kill switch is a blob](../design.md#rule-10-the-kill-switch-is-a-blob)
- [Orders the platform did not send](../design.md#orders-the-platform-did-not-send)
- [The session account check](../design.md#the-session-account-check)
- [How a component learns of a change](../design.md#how-a-component-learns-of-a-change)
- [A worker works through a span of decisions](../design.md#a-worker-works-through-a-span-of-decisions)
- [Strategies, schedules and decisions](../design.md#strategies-schedules-and-decisions)
- [What data reads for several strategies](../design.md#what-data-reads-for-several-strategies)
- [Where each series starts](../design.md#where-each-series-starts)
- [A lookback that crosses a change of series](../design.md#a-lookback-that-crosses-a-change-of-series)
- [Keep the order path isolated](../design.md#keep-the-order-path-isolated)
- [Faults are expected, and the platform checks itself while it runs](../design.md#faults-are-expected-and-the-platform-checks-itself-while-it-runs)
- [Every change can be undone or switched off](../design.md#every-change-can-be-undone-or-switched-off)
- [A release is checked where it runs, and nothing heals by hiding a fault](../design.md#a-release-is-checked-where-it-runs-and-nothing-heals-by-hiding-a-fault)
- [A strategy is judged over a sample, and runs unchanged through it](../design.md#a-strategy-is-judged-over-a-sample-and-runs-unchanged-through-it)
- [A backtest names what it could not have traded, and each model states how it fails](../design.md#a-backtest-names-what-it-could-not-have-traded-and-each-model-states-how-it-fails)
- [A fill is measured from the decision, and a position depends on a market it does not control](../design.md#a-fill-is-measured-from-the-decision-and-a-position-depends-on-a-market-it-does-not-control)
- [A result is measured against the risk it took, and size answers to what the owner can bear](../design.md#a-result-is-measured-against-the-risk-it-took-and-size-answers-to-what-the-owner-can-bear)
- [Data has a cost, except the data that cannot be recaptured](../design.md#data-has-a-cost-except-the-data-that-cannot-be-recaptured)
- [What these rules cost, and what they buy](../design.md#what-these-rules-cost-and-what-they-buy)
- [2026-10-28](../design.md#2026-10-28)
- [2026-10-29](../design.md#2026-10-29)
- [2026-10-30](../design.md#2026-10-30)
- [2026-11-01](../design.md#2026-11-01)
- [2026-11-02](../design.md#2026-11-02)
- [2026-11-04](../design.md#2026-11-04)
- [2026-11-05](../design.md#2026-11-05)
- [2026-11-06](../design.md#2026-11-06)
- [2026-11-07](../design.md#2026-11-07)
- [2026-11-09](../design.md#2026-11-09)
- [2026-11-10](../design.md#2026-11-10)
- [2026-11-11](../design.md#2026-11-11)
- [2026-11-21](../design.md#2026-11-21)
- [2026-11-22](../design.md#2026-11-22)
- [2026-11-24](../design.md#2026-11-24)
- [2026-11-25](../design.md#2026-11-25)
- [2026-11-26](../design.md#2026-11-26)
- [2026-11-27](../design.md#2026-11-27)
- [2026-11-28](../design.md#2026-11-28)
- [2026-11-29](../design.md#2026-11-29)
- [2026-11-30](../design.md#2026-11-30)
- [2026-12-01](../design.md#2026-12-01)
- [2026-12-02](../design.md#2026-12-02)
- [2026-12-03](../design.md#2026-12-03)
- [2026-12-04](../design.md#2026-12-04)
- [2026-12-05](../design.md#2026-12-05)
- [2026-12-06](../design.md#2026-12-06)
- [2026-12-07](../design.md#2026-12-07)
- [2026-12-08](../design.md#2026-12-08)
- [2026-12-09](../design.md#2026-12-09)
- [2026-12-10](../design.md#2026-12-10)
- [2026-12-13](../design.md#2026-12-13)
- [2026-12-14](../design.md#2026-12-14)
- [2026-12-15](../design.md#2026-12-15)
- [2026-12-16](../design.md#2026-12-16)
- [2026-12-17](../design.md#2026-12-17)
- [2026-12-18](../design.md#2026-12-18)
- [2026-12-19](../design.md#2026-12-19)
- [2026-12-22](../design.md#2026-12-22)
- [2026-12-23](../design.md#2026-12-23)
- [2026-12-24](../design.md#2026-12-24)
- [2026-12-25](../design.md#2026-12-25)
- [2026-12-26](../design.md#2026-12-26)
- [Considered and rejected](../design.md#considered-and-rejected)
