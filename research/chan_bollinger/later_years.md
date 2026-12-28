# The one test of chan_bollinger on later years

`chan_bollinger` trades the price spread between GLD, a fund that holds gold, and USO, a fund that holds oil futures. Its trading rule comes from prices up to 2012-04-09. This page says how it is tested once on the years after, before it spends years on paper in a **sample**, a stretch of paper trading whose length and bar are written down before it starts. It is merged before any price is loaded for the test, so no rule here can be fitted to the answer. The test ran on 2026-12-28 and failed, as [The result](#the-result) says. [#922](https://github.com/l3a0/ithildin-runtime/issues/922) holds the scope, [Entry 1](../../docs/research-log.md#entry-1-what-a-first-sample-of-chan_bollinger-could-show) of the research log holds the work behind the bar, and [Work the one test's figures out again](../../docs/what-a-person-runs.md#work-the-one-tests-figures-out-again) has the steps that check its figures.

The merge of this page approves loading the window. No setting changes after the load.

The load has a price. Once these years are read, no later strategy that trades GLD or USO can call them unseen, so each result there is labelled in-sample, as [a held-out window is spent once it is loaded](../../docs/design.md#a-backtest-is-judged-against-its-position-bias-and-a-significance-test-is-built-where-its-null-holds) says. That price is paid even where the run ends with no pass and no fail.

## What the result can and cannot say

The test can hold the sample closed until the owner rules. It cannot support the strategy, for two reasons.

1. No gate in [the team charter](../../docs/team-charter.md) spends a held-out window, so a pass moves the strategy through no stage.
2. Part of these years has been read before. [`held_out.toml`](../../src/ithildinruntime/data/held_out.toml) lists the reads that are known and names each setting that came from one. They are the 60-session lookback, the multiple that flags a price move, the size of a position and five risk limits. One read worked out this pair's 20-session z-scores over the whole window, and the lookback was chosen after it. A read nobody listed is unknown.

So every figure is labelled **exploratory and in-sample**, pass or fail. The report states how many earlier reads are listed and which settings came from them.

## The window

GLD and USO from 2012-04-10 to 2026-09-03, which is the window `gld-uso-2012-2026` on that list. A decision reads 60 sessions of prices, and the run reads none from before the window. So the first decision is on 2012-07-03, and there are 3,563 of them.

## The measure and the bar

1. **The measure** is the average daily net result over its standard deviation, times the square root of 252, as `sharpe_ratio` in `core/results.py` gives it. A session with no position counts as zero.
2. **The bar** is 0.40, which a strategy with no edge passes 5 percent of the time. The ratio is compared before it is rounded.
3. **No fall in the account ends the run early.** The limit that would retire the strategy on paper is not applied.
4. **The run also has to make at least 95 percent of its decisions**, which is 3,385 of 3,563. The rates below assume a strategy that decides every session.

The result is one of three.

**Table:** The three results

| Result | When | What follows |
| --- | --- | --- |
| Pass | The ratio is at least 0.40, and at least 3,385 decisions were made | This test no longer holds the sample's opening. [#917](https://github.com/l3a0/ithildin-runtime/issues/917) says what else does. The pass is no evidence for the strategy |
| Fail | The ratio is below 0.40, and at least 3,385 decisions were made | The sample does not open until the owner rules. The strategy is not retired by this alone |
| Neither | Fewer than 3,385 decisions were made | The sample does not open until the owner rules |

How often each comes up is known from Entry 1's simulations of the results of 2006 to 2012. These rates are exploratory, as every figure of that entry is. The backtest's ratio of 0.95 is flattered by a choice. The strategy fits its hedge between the two funds over the last 20 sessions, and the band it trades at over the last 20 as well. Fitting both over 15 sessions or over 25 removes the edge, as [Entry 1](../../docs/research-log.md#entry-1-what-a-first-sample-of-chan_bollinger-could-show) measured.

1. A strategy with the backtest's edge, a ratio of 0.95, passes 99 percent of the time.
2. One with half that edge passes 60 percent of the time, so it fails about 4 times in 10.
3. One with no edge passes 5 percent of the time. If the two funds' drift of 2006 to 2012 came back that would be 1 percent, and 17 percent if it reversed.
4. The smallest edge that passes 4 times in 5 is a ratio of 0.62. So a failure says that no edge of that size was shown, not that there is none.

Five more outcomes keep the sample closed until the owner rules.

1. The run never completes.
2. A mistake is found in how the run traded, once its result is saved.
3. The figures are worked out again after a mend of their code, and the two sets disagree on the result. The mended set stands at all only where its pull request shows that the old code broke a rule on this page.
4. The window's last bar contradicts itself while a position in that fund is held. The report says so beside the outcome.
5. The saved prices and fills give no ratio, because a close is zero or below while a position in that fund is held, or because no order ever filled.

## How the run trades

The run goes through every stage of the platform, from data to the simulated broker, with one decision at each session's close. It reads the strategy's tracked file as it is, limits and costs included. The account's own caps are loose, and shares go to a billionth, as in the platform's replication of the backtest. Each order fills in full at the close its decision read.

**Table:** What the run does where it does not simply trade

| What happens | What the run does | Is the decision made? |
| --- | --- | --- |
| The model cannot tell whether it should be long, short or flat | No order goes out. The position is kept and marked at the close, and the next session decides afresh | No |
| A price bar contradicts itself, such as a high below its low | No order goes out from any decision that reads the bar, which is that session's and the 59 after it, and the position is kept. The orders of the decision before still fill at that decision's close. The position is valued at the bar's own close, as it arrived | No |
| The day's loss passes the strategy's loss stop, a tenth of the $9,936 each position is sized to | The platform refuses that decision's orders, exits included. The run clears the stop before the next session, as a person would have to. Where the model had no answer that session either, both are recorded, one decision is not made, and the report counts it under the stop | No |
| The risk gate refuses an order because it would pass a limit on shares or dollars | Neither order of that decision goes out, the position is kept, and the next session decides afresh | No |
| One of the strategy's limits cuts a target | The run trades the smaller target | Yes |
| A price is flagged, for a large move or for a close below the bar's low | The run records the flag with each decision it was up in, and goes on | Yes |
| Anything else, such as another halt, a price that could not be read, or an error | The run is void and reports no figure | |

The last row takes in everything the rows above leave out, on purpose. A halt that came from the run's own set-up would otherwise count as an ordinary decision not made, and the window would be spent on it.

Four things follow from these rows.

1. Three contradictory bars more than 60 sessions apart leave 180 decisions not made, which is past the 178 a pass or a fail allows. The result is then Neither, with the window spent.
2. A wrong price that moves too little to be flagged passes as a real move. The report names each price that was flagged, and whether a fill or the position's value used it, so a reader can look one up.
3. On paper a contradictory bar would also hold the account until a person releases it. The run has no person, so it goes on by itself once the prices can be read.
4. A contradictory bar's close can be wrong, and [a flag never replaces a price](../../docs/design.md#a-backtest-uses-nothing-it-could-not-have-known-and-each-figure-it-quotes-has-one-definition). No order fills at that close. A held position gains by the error on that session and loses it on the next, or the reverse, so the average stays. A large error widens the daily swings, which pulls the ratio toward zero and can turn a pass into a fail. A small one can move the ratio slightly either way. The deepest fall, the longest time below an earlier high, the average exposure and the average daily change keep the error, and the standard error and the intervals move with the ratio. On the last session nothing reverses it, so [that case goes to the owner](#the-measure-and-the-bar).

The gate's refusal can come up on a sound target. It counts each fund at the larger of what is held and what the order leaves, so a position that turns from long to short while the hedge ratio moves can pass the limit on the way. On 2006 to 2012 that count reached 1.453 times the position's size, against a limit of 1.5.

The prices are adjusted for USO's reverse split of 2020, so before it one share in the file stands for eight that traded. The limits on shares are read on the file's shares, which is the scale the sample would trade on.

## What it costs to trade

The costs are the strategy's tracked ones, whose fees are those of January 2027. Some are charged per dollar and some per share. A fee per dollar is the same on both sides of a split, because price times shares is. A cost per share is not. So on each session before 2020-04-29, the first session of USO's one-for-eight reverse split, each cost per share of USO is charged eight times over, and from that session on once. The ratio and the date come from [`splits.csv`](../../src/ithildinruntime/data/splits.csv). A split counts only where the price file is dated on or after it, because an older file is not adjusted for it.

One cost is too low on part of the window. The gap between the quoted midpoint and the fill is charged as a share of the price, 0.0026 percent for GLD and 0.014 percent for USO, measured on quotes of late 2026. A quoted spread is at least one cent, so half of it is at least half a cent a share. That is more than the charge wherever a GLD share cost less than about $192, or a USO share less than about $36. So the result is flattered on those sessions, and the report counts them for each fund. The rates themselves do not change, because no setting does.

## Which code runs

1. The run refuses any commit but the one on `main` that last changed this page. The run is made from that commit even if `main` has moved on. One change on `main` still refuses it: [`held_out.toml`](../../src/ithildinruntime/data/held_out.toml) has to be the same there as at that commit. So nothing merges to that file between this page's merge and the last repeat, or a dated line here comes with it.
2. A mend to the code goes through a pull request that also adds a dated line to [Mends](#mends) below. Its merge approves the mended code, and rule 1 then names it.

## What is saved, and what may be repeated

Reading the prices again is another load of the window. So the run saves everything its figures come from before it works out one.

1. **What.** The load's record, the commit, the strategy's hash, the date of each price file, both closes of every session, every fill, the shares held at the end, what stopped or changed each decision, and each flagged price with the decisions it was flagged in.
2. **Where.** A file on the machine that ran it, with its SHA-256 beside it, and then the private backup bucket of marketlake, the system that records the market data, beside the load's record. A file that no longer matches its SHA-256 is not sent. The bucket's copy is written once and never replaced. This repository gets summary figures and the file's SHA-256, and no price series.
3. **When a figure appears.** Only once the bucket holds the file, so nobody who has seen a result can lose it and load again.
4. **Before that file exists on the machine that ran it, a fault may be repeated.** A fault is a price that could not be read, a halt the table above calls void, an error, or a machine that stopped. The run prints the fault and how many decisions it had made, with every other number masked. The repeat names the newest load, that load's work folder and the reason. The command refuses an older load, one still running, a folder that does not carry the load's own mark, and one that holds any file of a result, finished or not. Where no folder carries the mark, or the run died as it wrote the result, the owner rules.
5. **Once that file exists on that machine, nothing is loaded again**, whether or not the bucket holds it yet. A mistake in how the figures are worked out is mended and they are worked out again from the file, and both sets are reported. A mistake in how the run traded goes to the owner.
6. **Every load is listed**, a failed one included, in the pull request that reports the result.

A void run leaves its trades and prices in its work folder, which is enough to work out how it was doing. Three rules keep that from choosing the mend.

1. Nobody works out a profit, a ratio or a position's result from a void run's folder.
2. The mend's pull request says what was read there to find the fault.
3. A mend that changes how a decision is treated changes a rule of this page. It goes to the owner as a change of rule, before any repeat, and not as a fault in the code.

## What the report holds

Each simulation runs 10,000 times from the seed 922001.

1. The measure, its standard error and its 90 percent interval, from whole positions drawn with replacement as [Entry 1's rule 3](../../docs/research-log.md#rule-3-a-strategy-with-an-edge) draws them. A last position that closed is drawn with the sessions after it. One still open is left out of the draws, stays in the measure and is named. The interval takes no account of how the settings were chosen.
2. The average net result a year as a share of the $9,936, with the interval from the same draws.
3. The measure before cost, and the costs a year.
4. The deepest fall, the longest time below an earlier high, the count of positions, the share that won with the average win, the average loss and the best five positions' share of the profit, and the longest losing streak.
5. Each fund's average signed exposure and average daily change.
6. The decisions not made, by kind, the sessions a limit cut, and how many decisions read a price flagged for its move or for a close below the low, a halted decision included. Each flagged price is named by its session, fund and rule, with how many decisions it was flagged in and whether a fill or the position's value used it. For a bar that contradicts itself, the use named is of that bar's close.
7. What the net result leaves out. That is borrowing, what short proceeds earn, interest on a debit, and the gap between the close the decision read and an auction's own price. The sessions on which each fund's own spread cost more than was charged are counted.
8. The commit the run was made from, and the commit the figures were worked out from, which differ after a mend of the figures' code.

It quotes no p-value. Nobody knows how many settings were tried before these were picked, and [such a pick quotes none](../../docs/design.md#a-backtest-is-judged-against-its-position-bias-and-a-significance-test-is-built-where-its-null-holds).

It runs no other setting, no late fill and no version without the strategy's timing on these years, because each would be another use of the window.

## How it was rehearsed

The same command ran from the load to the printed report before this page was merged, on three sets of prices, and none read a price of the window. [`rehearse.py`](rehearse.py) runs the first two by hand, and `tests/test_research_later.py` runs the third on every pull request.

1. **On 2006-04-26 to 2012-04-09**, against Entry 1's own code from the same first decision, 2006-07-20.
2. **On made-up prices over the window's own 3,622 sessions**, with the real calendar and the real record of splits.
3. **On made-up prices over some months** that hold a split inside a position, a day past the loss stop, decisions the model cannot make, and a last position that closed. The same tests put a contradictory bar in the middle of a run, once before any order and once a session after one, and near the end of a run that holds a position.

## Mends

None.

## The result

The test ran once, on 2026-12-28, and failed. [Entry 2](../../docs/research-log.md#entry-2-the-one-test-of-chan_bollinger-on-2012-to-2026) of the research log holds every figure. No rule above changed after the prices were loaded. On 2026-12-28 the strategy was retired, so its sample never opens.
