# The one test of chan_bollinger on later years

`chan_bollinger` trades the price spread between GLD, a fund that holds gold, and USO, a fund that holds oil futures. Its settings come from prices up to 2012-04-09. This page says how it is tested once on the years after, before it spends years on paper. It is merged before any price is loaded for the test, so no rule here can be fitted to the answer. [#922](https://github.com/l3a0/ithildin-runtime/issues/922) holds the scope, and [Entry 1](../../docs/research-log.md#entry-1-what-a-first-sample-of-chan_bollinger-could-show) of the research log holds the work behind the bar.

The merge of this page approves loading the window. No setting changes after the load.

## What the result can and cannot say

The test can stop the strategy. It cannot support it, for two reasons.

1. No gate in [the team charter](../../docs/team-charter.md) can be passed on a stretch of past prices, so a pass moves the strategy through no stage.
2. Part of these years has been read before. [`held_out.toml`](../../src/ithildinruntime/data/held_out.toml) lists the reads that are known and names each setting that came from one. One read worked out this pair's 20-session z-scores over the whole window, and the 60-session lookback was chosen after it. A read nobody listed is unknown.

So every figure is labelled **exploratory and in-sample**, pass or fail. The report states how many earlier reads are listed and which settings came from them.

## The window

GLD and USO from 2012-04-10 to 2026-09-03, which is the window `gld-uso-2012-2026` on that list. A decision reads 60 sessions of prices, and the run reads none from before the window. So the first decision is on 2012-07-03, and there are 3,563 of them.

## The measure and the bar

1. **The measure** is the average daily net result over its standard deviation, times the square root of 252, as `sharpe_ratio` in `core/results.py` gives it. A session with no position counts as zero.
2. **The bar** is 0.40, which a strategy with no edge passes 5 percent of the time. The ratio is compared before it is rounded.
3. **No fall retires the strategy**, because a test on past data stops for nothing.
4. **The run also has to make at least 95 percent of its decisions**, which is 3,385 of 3,563. The rates below assume a strategy that decides every session.

The result is one of three.

**Table:** The three results

| Result | When | What follows |
| --- | --- | --- |
| Pass | The ratio is at least 0.40, and at least 3,385 decisions were made | The sample may open. The pass is no evidence for the strategy |
| Fail | The ratio is below 0.40, and at least 3,385 decisions were made | The sample does not open until the owner rules. The strategy is not retired by this alone |
| Neither | Fewer than 3,385 decisions were made | The sample does not open until the owner rules |

How often each comes up is known from Entry 1's simulations of past results.

1. A strategy with the backtest's edge, a ratio of 0.95, passes 99 percent of the time.
2. One with half that edge passes 60 percent of the time, so it fails about 4 times in 10.
3. One with no edge passes 5 percent of the time. If the two funds' drift of 2006 to 2012 came back that would be 1 percent, and 17 percent if it reversed.
4. The smallest edge that passes 4 times in 5 is a ratio of 0.62. So a failure says that no edge of that size was shown, not that there is none.

Three more outcomes keep the sample closed until the owner rules.

1. The run never completes.
2. A mistake is found in how the run traded, once its result is saved.
3. The figures are worked out again after a mend of their code, and the two sets disagree on the result. The mended set stands at all only where its pull request shows that the old code broke a rule on this page.

## How the run trades

The run goes through every stage of the platform, from data to the simulated broker, with one decision at each session's close. It reads the strategy's tracked file as it is, limits and costs included. The account's own caps are loose, and shares go to a billionth, as in the platform's replication of the backtest. Each order fills in full at the close its decision read.

**Table:** What the run does where it does not simply trade

| What happens | What the run does | Is the decision made? |
| --- | --- | --- |
| The model cannot tell which unit it holds | No order goes out. The position is kept and marked at the close, and the next session decides afresh | No |
| A price bar contradicts itself, such as a high below its low | The same. Every decision that reads the bar halts, which is that session's and the 59 after it | No |
| The day's loss passes the strategy's loss stop, a tenth of the $9,936 each position is sized to | The platform refuses that decision's orders, exits included. The run clears the stop before the next session, as a person would have to | No |
| The risk gate refuses an order because it would pass a limit on shares or dollars | Neither order of that decision goes out, the position is kept, and the next session decides afresh | No |
| One of the strategy's limits cuts a target | The run trades the smaller target | Yes |
| A price moved far enough to be flagged | The run records the flag and goes on | Yes |
| Anything else, such as another halt, a price that could not be read, or an error | The run is void and reports no figure | |

The last row is closed on purpose. A halt that came from the run's own set-up would otherwise count as an ordinary decision not made, and the window would be spent on it.

The gate's refusal can come up on a sound target. It counts each fund at the larger of what is held and what the order leaves, so a position that turns from long to short while the hedge ratio moves can pass the limit on the way. On 2006 to 2012 that count reached 1.453 times the position's size, against a limit of 1.5.

The prices are adjusted for USO's reverse split of 2020, so before it one share in the file stands for eight that traded. The limits on shares are read on the file's shares, which is the scale the sample would trade on.

## What it costs to trade

The costs are the strategy's tracked ones, whose fees are those of January 2027. Some are charged per dollar and some per share. A cost per dollar is the same on both sides of a split, because price times shares is. A cost per share is not. So on each session before 2020-04-29, the first session of USO's one-for-eight reverse split, each cost per share of USO is charged eight times over, and from that session on once. The ratio and the date come from [`splits.csv`](../../src/ithildinruntime/data/splits.csv). A split counts only where the price file is dated on or after it, because an older file is not adjusted for it.

## Which code runs

1. The run refuses any commit but the one on `main` that last changed this page. A changed setting, cost, stage or library after it therefore refuses the run. The run is made from that commit even if `main` has moved on.
2. A mend to the code goes through a pull request that also adds a dated line to [Mends](#mends) below. Its merge approves the mended code, and rule 1 then names it.

## What is saved, and what may be repeated

Reading the prices again is another load of the window. So the run saves everything its figures come from before it works out one.

1. **What.** The load's record, the commit, the strategy's hash, the date of each price file, both closes of every session, every fill, the shares held at the end, and what stopped or changed each decision.
2. **Where.** A file on the machine that ran it, and then marketlake's private backup bucket, beside the load's record. It is written there once and never replaced. This repository gets summary figures and the file's SHA-256, and no price series.
3. **When a figure appears.** Only once the bucket holds the file, so nobody who has seen a result can lose it and load again.
4. **Before that file exists, a fault may be repeated.** A fault is a price that could not be read, a halt the table above calls void, an error, or a machine that stopped. The run prints the fault and how many decisions it had made, with every other number masked. The repeat names the earlier load and the reason.
5. **Once that file exists, nothing is loaded again.** A mistake in how the figures are worked out is mended and they are worked out again from the file, and both sets are reported. A mistake in how the run traded goes to the owner.
6. **Every load is listed**, a failed one included, in the pull request that reports the result.

## What the report holds

Each simulation runs 10,000 times from the seed 922001.

1. The measure, its standard error and its 90 percent interval, from whole positions drawn with replacement as [Entry 1's rule 3](../../docs/research-log.md#rule-3-a-strategy-with-an-edge) draws them. A last position that closed is drawn with the sessions after it. One still open is left out of the draws, stays in the measure and is named. The interval takes no account of how the settings were chosen.
2. The average net result a year as a share of the $9,936, with the interval from the same draws.
3. The measure before cost, and the costs a year.
4. The deepest fall, the longest time below an earlier high, the count of positions, the share that won with the average win, the average loss and the best five positions' share of the profit, and the longest losing streak.
5. Each fund's average signed exposure and average daily change.
6. The decisions not made, by kind, and the sessions a limit cut or a flag marked.
7. What the net result leaves out. That is borrowing, what short proceeds earn, interest on a debit, and the gap between the close the decision read and an auction's own price.

It quotes no p-value. Nobody knows how many settings were tried before these were picked, and [such a pick quotes none](../../docs/design.md#a-backtest-is-judged-against-its-position-bias-and-a-significance-test-is-built-where-its-null-holds).

It runs no other setting, no late fill and no version without the strategy's timing on these years, because each would be another use of the window.

## How it was rehearsed

The same command ran from the load to the printed report before this page was merged, three times, and none read a price of the window. [`rehearse.py`](rehearse.py) runs the first two by hand, and `tests/test_research_later.py` runs the third on every pull request.

1. **On 2006-04-26 to 2012-04-09**, against Entry 1's own code from the same first decision, 2006-07-20.
2. **On made-up prices over the window's own 3,622 sessions**, with the real calendar and the real record of splits.
3. **On made-up prices over some months** that hold a split inside a position, a day past the loss stop, decisions the model cannot make, and a last position that closed.

## Mends

None.
