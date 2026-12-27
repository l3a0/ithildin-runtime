# Research log

This page records what the platform's research tried, what came out, and what was written down before each result was seen. A result found by looking at data is exploratory. It can stop an idea or justify a closer look, and it never supports a strategy. The [research pins](../CLAUDE.md#research-pins) say why.

Each entry has two parts. Its rules come first and are committed before any figure they govern is computed. Its figures come after, each worked out by seeded code under `research/` and held by a test.

## Contents

- [Entry 1: what a first sample of chan_bollinger could show](#entry-1-what-a-first-sample-of-chan_bollinger-could-show)

## Entry 1: what a first sample of chan_bollinger could show

`chan_bollinger` trades the price spread between GLD, a fund that holds gold, and USO, a fund that holds oil futures. The board has to choose how long its first registered sample on paper runs and how sure its answer has to be. This entry works out what each choice buys, from the strategy's own past results. [#916](https://github.com/l3a0/ithildin-runtime/issues/916) holds the scope, and [#41](https://github.com/l3a0/ithildin-runtime/issues/41) the four choices.

**Every figure in this entry is exploratory.** Chan chose the rule and its 20-session lookback on these same years, so the strategy's result here is flattered by that choice.

### What was known when the rules were written

These were already in the repository or on its issues. No rule below was written blind to them.

1. The strategy's Sharpe ratio, its yearly average result over its yearly spread, is 0.9647 before any cost over 1,480 sessions. A strategy with no edge has a ratio of zero.
2. It decided on 1,461 sessions and held a position after 1,146 of them. It held 77 positions, for 14 sessions at the median and 40 at most, with the last still open. A position runs from flat to flat, and a move straight from long to short stays inside one.
3. Its worst day lost 6.6 percent of G, the $9,936 gross that each position is sized to.
4. A sibling repository, [quantitative-trading](https://github.com/l3a0/quantitative-trading), tested the link between GLD and USO on these years in its Entry 29 and found none, even at the 90 percent level.
5. The same repository's Entry 26 found a Sharpe ratio of 1.016 with each trade one close late, and 0.564 with each two closes late, both before cost.

### The data

Every figure reads the daily closes of GLD and USO from 2006-04-26 to 2012-04-09, in the two files that quantitative-trading saved from Chan's own data. Nothing here reads either price after 2012-04-09. [#922](https://github.com/l3a0/ithildin-runtime/issues/922) reads the later years once, after this entry has fixed the measure, the null and every range.

### Rule 1: the measure and the pass rule

1. **A daily result** is `net` from `strategy_result` in `core/results.py`, at the costs `chan_bollinger.toml` tracks. A flat session counts as zero.
2. **The measure** is the average daily result over its standard deviation, times the square root of 252, which is the Sharpe ratio `sharpe_ratio` gives. A year is 252 sessions and a month is 21.
3. **A sample passes** when it reaches its registered size, was not retired on the way, and its measure is at or above the bar.
4. **The bar** for a sample of n sessions at level α is the value that a strategy with no edge, under rule 2, reaches in a share α of runs, rounded up to two decimals. Levels of 5, 10 and 20 percent are worked out.
5. **The backtest's edge** is the measure over the 1,461 decisions from 2006-06-21, after the tracked costs. It carries its standard error and a 90 percent interval from rule 3's resampling, with 10,000 runs.
6. **The smallest effect worth acting on** is half the backtest's edge. [#916](https://github.com/l3a0/ithildin-runtime/issues/916) and [#922](https://github.com/l3a0/ithildin-runtime/issues/922) both named half before any figure here. It also fits published evidence: McLean and Pontiff's "Does Academic Research Destroy Stock Return Predictability?" (2016) found returns 58 percent lower after publication, on average over 97 predictors, and Chan published this rule in 2013. Beside it stands the smallest effect each sample can detect, because a registration may only name an effect its sample can find.

### Rule 2: a strategy with no edge

The null is that the market's changes owe nothing to the positions held. Each run is built this way.

1. The positions stay as they were, in order, as dollars held in each leg into each session. So do the costs charged each session.
2. Each leg's daily percent changes lose their own average over the window, which takes the drift out.
3. The changes are drawn in blocks of 15 sessions with replacement, wrapping from the end of the window to its start. One draw serves both legs, so what GLD and USO did on a day stays together. A position lasted 1,146 ÷ 77 ≈ 15 sessions on average.
4. A run of n sessions starts at the opening of a position picked at random and wraps in the same way.

The bar comes from 10,000 runs, and how often no edge passes it comes from 10,000 others. Three figures stand beside that rate, and none changes the bar: the bar the normal approximation gives, the rate with blocks of 5 and of 40 sessions, and the rate when rule 3's resampling supplies an edge of zero.

The backtest's own p-value uses the same null over all 1,461 sessions, with 10,000 runs. Its score takes out the drift the positions earned: each day's result less the dollars held into the day times each leg's average change.

**The code is checked where the answer is known**, each over 1,155 runs at the 5 percent level with 499 draws a run. A check passes when the share of runs that find an edge sits inside the two-sided 95 percent binomial band around 5 percent.

1. The strategy's own positions against changes drawn by step 3, which hold no edge, have to land inside the band.
2. Made-up changes whose days are correlated 0.3, under positions held 10 days, have to land inside the band with blocks of 15 and outside it with single days.
3. A planted edge has to be found in more than half the runs.

### Rule 3: a strategy with an edge

The strategy's own daily results are cut at each opening of a position. One piece is a position with the flat sessions after it, up to the next opening. Pieces are drawn with replacement and joined until a run has n sessions. So wins, losses and streaks keep the shape the strategy gave them. The last position is left out, because the window ends inside it.

One constant is added to every session that a position was held into, chosen so that all the pieces together have exactly the edge wanted. Four edges are used: the backtest's, half of it, none, and each value searched for the smallest effect a sample detects.

Each figure uses 10,000 runs. Power is the share of runs that pass under rule 1, with the retiring limit of rule 5 in force. The power without the limit stands beside it.

1. **Sizes.** 1, 2, 3 and 5 years, and the four lengths [#41](https://github.com/l3a0/ithildin-runtime/issues/41) lists: 6.7, 4.9, 3.5 and 2.0 years, each at its own level.
2. **The lower bound on trades** for a size is the count of positions the backtest opened per session times the sample's sessions, rounded down. Power at that bound ends each run as its last counted position closes. The time to reach the bound is the median run's, with the 5th and 95th percentiles.
3. **The smallest effect detected** is the smallest edge, to two decimals, whose power reaches 80 percent, and 70 percent for the rows of [#41](https://github.com/l3a0/ithildin-runtime/issues/41) that name 70.

### Rule 4: two worse assumptions, and no timing

1. **One session late.** The shares each decision asked for are filled at the next session's close. The fill rule, the accounting and the costs stay the same. The last decision never fills.
2. **A higher cost.** Every rate in every term is multiplied by 5. That covers a share quoted one cent wide at any GLD price above $38.50 and any USO price above $7.20. The extra cost is also stated as a yearly share of G, so it can be read against the cost of holding overnight, which no term holds.
3. **Under each**, the edge becomes that run's own, half of it is taken from that, and the bar and the retiring limit stay as rules 1 and 5 set them, because a sample would be judged by the registered ones.
4. **No timing.** The average signed share of G held in each leg after a decision is held on every session, rebalanced at each close through the same fills, accounting and costs.
5. **Neighbouring settings.** Each setting moves one step each way with the others unchanged: both windows to 15 and to 25 sessions, the entry to 0.75 and to 1.25, and the exit to −0.25 and to 0.25. A step is a quarter of the setting, and a quarter of a standard deviation for the exit. The size G changes no Sharpe ratio before rounding, so it has no neighbour here. A run starts at the first decision its settings can make, and is flat before it.

None of these is a candidate to adopt. Adopting one would be a new variant.

### Rule 5: the retiring limit

The retiring check compares the fall of the strategy's total from its peak with a limit. The candidates are 10 to 100 percent of G in steps of 5.

1. For each candidate, rule 3's runs say how often it retires a strategy with the backtest's edge, with the smallest effect and with none, in 1 year and in 5 years. For a strategy with no edge the runs are rule 2's.
2. **The limit used for power** is the smallest candidate that retires a strategy with the backtest's edge in at most 5 percent of runs over 5 years. Where none does, it is the largest.
3. **The widening.** Past data marks a position at the close, and the live check marks it at the decision, 20 minutes before. No price inside a session was recorded for these years, so the move of those 20 minutes is assumed. It is normal, independent from day to day, and holds twice the share of a day's variance that 20 of 390 minutes would, because trading bunches near the close. That is 40 ÷ 390 of the variance of a held day's result. The deepest fall over 5 years is worked out with and without it, at the backtest's edge. The limit widens by the 95th percentile of the difference, rounded up to a whole percent of G.

### Rule 6: the falls and losing streaks to expect

A losing streak is a run of closed positions that each lost after cost. For 1, 2, 3 and 5 years, each range runs from the 5th percentile at the backtest's edge to the 95th percentile at the smallest effect. Using the smaller edge for the top is what widens it for a backtest that flatters. The top of the fall widens again by rule 5's step 3, and the top of the streak by one position.

### Rule 7: the test of the link

1. **The null** is that GLD and USO share no stable long-run link, so the gap between them can wander without limit.
2. **The test** is the Engle-Granger cointegration test, `coint(USO, GLD, trend="c", maxlag=1, autolag=None)` in statsmodels 0.15.0, over all 1,500 closes from 2006-04-26 to 2012-04-09, at the 5 percent level. USO is the dependent leg because the strategy regresses USO on GLD, and one lag is what the sibling repository's tests used.
3. **What a failed test does.** It stops nothing, because the strategy does not claim the link. It is recorded in the registration as failed. The specification then says that no long-run link was shown, that the bet is on short moves of the spread back to its own 20-session average, and that nothing forces that return. A test that passes would support nothing either, because the data was already read.
4. **The half-life** is the time the gap takes to close half of a stretch. The gap is what is left after one regression of USO on GLD over the same closes. Its daily change is regressed on its level the day before, and the half-life is −ln 2 over that slope, in sessions. A slope at or above zero has no half-life. The code is checked on a hand case, and on 200 made-up series of 1,500 days whose slope is −0.1. It passes when their median half-life is within 10 percent of 6.93 sessions.
5. **No test runs on the spread's distance from its own 20-session average.** That distance returns to zero by how it is built, so the test would pass on any two prices.
6. **The tests already run on this pair** are counted. The sibling repository ran one, and how many Chan ran is unknown.

USO holds oil futures and sells each month's contract to buy the next, so its price carries the gain or loss of that roll as well as oil's own moves. The test and the strategy both read that price.

### Rule 8: the reading that would show a break

The bet is that the spread keeps coming back to its average. So the reading is **how many decisions in a row the z-score has kept one sign**, the newest included. The z-score is the spread's distance from its 20-session average, in standard deviations. A long count means the spread has not come back.

1. **Its start.** Sessions before the first change of sign are left out, because the count would start in the middle.
2. **The break periods left out** are named by dated market events, not by the reading: 2008-07-14, the day Chan dates oil's peak to, to 2009-03-09, when the S&P 500 closed at its low, and 2011-08-05, when S&P cut the credit rating of the United States, to 2011-10-03, that autumn's low close of the S&P 500.
3. **The split.** The range comes from the sessions before the first break period. The false alarms come from the sessions after it, less the second.
4. **The range** runs from 1 to the largest count in its sessions, rounded up to a multiple of 5.
5. **What is reported.** The share of the other sessions outside the range, how many separate times it happened, the largest count in each break period, and the average daily result on sessions that follow a reading outside the range beside the rest.
6. **One reading is tried.** The events of 2020 lie in years not read, so their values are not measured.

### Rule 9: the two gaps to the close

A paper order goes out 20 minutes before the close, and Alpaca fills it then. So each fill, and the midpoint each decision read, sits 20 minutes from the official close the backtest used.

1. **The null** for each gap is that it averages zero. A gap is signed so that a positive one cost the order, as a share of the price.
2. **The test** is a two-sided t-test at the 5 percent level, over the days on which a position opens or closes, one for each leg. Those days are counted as independent, two to a position.
3. **The figure** is the smallest average gap found 80 percent of the time in each size of sample, beside the gap the cost terms assume. The daily spread of the 20-minute move is rule 5's assumption applied to each leg's own changes, for both gaps, because no price inside a session was recorded.

### Rule 10: the control on false discoveries

A batch of tests needs a control on the share of its passes that are false. An online control sets each test's level as the tests arrive, before the size of the batch is known. Three are compared: LOND, by Javanmard and Montanari (2015), LORD++, by Ramdas and others (2017), and SAFFRON, by Ramdas and others (2018).

1. The level each gives the first test is worked out for batch rates of 10, 20, 30 and 50 percent, with the sequence each paper publishes and with a sequence that gives half its weight to the first test. LORD++ and SAFFRON start with half the wealth they are allowed, and SAFFRON's threshold is 0.5.
2. The batch rate each needs for a first level of 5, 10 and 20 percent is worked out the same way, or stated as none below 100 percent.
3. The second test's level is shown after a first pass and after a first failure, at a batch rate of 30 percent.

### Rules added in review, 2026-12-27

The first review round found four gaps and four errors in the rules above. The rules above stand as they were committed, and this section says what changes. The additions were committed before this repository's code computed their figures. They were not written blind, because a reviewer had already worked out the first, the second and the fourth in code of its own.

1. **The drift a sample keeps.** The measure reads what the strategy earned, so a sample keeps whatever its legs' drift paid to the direction the positions lean. The bar comes from changes with that drift taken out. Rule 2's runs are repeated with each leg's average change of 2006 to 2012 added back, and again with its sign reversed. The figure is how often each passes the bar, in every size of rule 3 and in the one-time test below.
2. **Whether a sample reaches its lower bound on trades.** The bound is the average count for the length, so many samples close fewer positions than that. The figures are the share of rule 3's runs, at the backtest's edge, that close at least the bound's count within the length, and the share that do so and pass.
3. **The size of the one-time test.** [#922](https://github.com/l3a0/ithildin-runtime/issues/922) tests the strategy once on later years, over the 3,563 sessions from 2012-07-03 to 2026-09-03, at a level of 5 percent. That count comes from the exchange's calendar, and no price of those years is read. Its bar, its rate with no edge and its power at the backtest's edge and at half of it are worked out as in rules 2 and 3. No retiring limit applies, because a test on past data stops for nothing.
4. **How the profit was spread.** The hit rate stands beside the share of the total result that the five best positions made, and the longest run of sessions below an earlier high.

These corrections apply to the text above.

1. **The link tests known.** Three earlier runs are known, not one. quantitative-trading's [Entry 21](https://github.com/l3a0/quantitative-trading/blob/19aadbeb9730bf34f724af5688669b6bc208d136/docs/replication-log.md#entry-21-price-spread-log-price-spread-and-ratio-chans-algorithmic-trading) ran the test of rule 7 with each leg in turn on the left, and its [Entry 29](https://github.com/l3a0/quantitative-trading/blob/19aadbeb9730bf34f724af5688669b6bc208d136/docs/replication-log.md#entry-29-gld-gdx-and-uso-around-july-2008-chans-algorithmic-trading) ran another kind. Entry 21 had already published the answer to rule 7's own form, −1.5150. So rule 7 repeats a known result, and it was not written blind to it.
2. **The p-value of rule 2 is not quoted.** Chan picked these settings after trying others, and nobody knows how many. design.md lets a pick with an unknown count of tries [quote no p-value](design.md#a-backtest-is-judged-against-its-position-bias-and-a-significance-test-is-built-where-its-null-holds). The function that works one out stays, because rule 2's three checks run it.
3. **The later years have been read by others.** Rule 8 calls them years not read, and this entry reads none of them. [`held_out.toml`](../src/ithildinruntime/data/held_out.toml) lists the reads that are known. One worked out this pair's z-scores over all of them on 2026-11-24, and a break reading counts those same z-scores. Another set G, the gross each position is sized to.
4. **The two windows moved together.** Rule 4 calls each setting moved alone, yet its first two neighbours move the hedge's window and the band's window as one. So they cannot say which window matters.

### What these figures cannot hold

1. **The costs are of late 2026 and January 2027**, charged on every year from 2006. The largest part is the gap from the midpoint to the fill. It is assumed from quotes, and no fill has measured it.
2. **Holding overnight is not charged.** The borrow fee, the interest and what the short proceeds earn are unknown, not zero.
3. **Each trade fills at the close its signal read**, a price no live order reaches. The late run bounds that from one side only.
4. **Shares are cut to a billionth**, as in the replication, where paper trades whole ones.
5. **Pieces are joined as if they were independent**, so a run of bad positions that belong to one market event is broken up.

### The figures

`python -m research.chan_bollinger` works every figure out again, and `tests/test_research_figures.py` holds each one and each table below. G is $9,936. Every figure here is exploratory.

#### What the backtest earned

1. **The edge.** After cost the strategy's Sharpe ratio is 0.95 over 1,461 sessions, with a standard error of 0.40. The 90 percent interval from resampled positions runs from 0.33 to 1.59. It allows for no choice of settings.
2. **The result.** It earned 17.9 percent of G a year, with a yearly spread of 19.0 percent. The costs came to 0.47 percent of G a year. Its deepest fall was 23 percent of G.
3. **The positions.** 46 of 77 made money. The average win was 4.4 percent of G and the average loss 3.1 percent. These 77 positions are the count of independent results.
4. **Against no edge.** With the drift taken out, a strategy with no edge does as well in 0.16 percent of runs. That p-value reads the null of rule 2 over 10,000 runs, and it takes the 20-session windows as given.

#### The result rests on the 20-session windows

**Moving both windows by five sessions removes the edge.** At 15 sessions the Sharpe ratio is −0.20, and at 25 it is 0.07. design.md asks for a setting that sits among good neighbours, because a lone peak is more likely an accident of the sample. Chan calls 20 near-optimal with the benefit of hindsight. The interval, the p-value and every power figure below take 20 as given, so each reads better than the evidence is. The entry and the exit are not like this. Each moves the ratio by less than 0.2.

**Table:** The Sharpe ratio after cost of the strategy and of each run beside it

| Run | Sharpe ratio |
| --- | --- |
| As tracked | 0.95 |
| Each decision one session late | 1.00 |
| Every cost times five | 0.85 |
| The same average exposure, no timing | −0.73 |
| Windows of 15 sessions | −0.20 |
| Windows of 25 sessions | 0.07 |
| Entry at 0.75 | 0.96 |
| Entry at 1.25 | 0.78 |
| Exit at −0.25 | 1.05 |
| Exit at 0.25 | 0.93 |

The average signed exposure is −20 percent of G in GLD and −5 percent in USO, while GLD rose 20 percent a year on average and USO fell 2 percent. Held with no timing, that exposure loses 3.8 percent of G a year. So the strategy's result does not come from the direction its positions lean.

Trading one session late earns slightly more, not less. Costs five times higher take 2.35 percent of G a year, 1.88 percent more than the tracked ones. A cost of holding overnight would have to reach about that size to do the same.

#### How often a strategy with no edge passes

The bar sits a little below the normal one. Costs pull a strategy with no edge below zero, which accounts for about 0.02 of that. Changing the length of the blocks, or drawing pieces instead, moves the rate by less than 1.5 points.

**Table:** The bar, and how often a strategy with no edge passes it

| Years | Level | Bar | Normal bar | Passes | Blocks of 5 | Blocks of 40 | Pieces |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | 5% | 1.60 | 1.64 | 4.9% | 4.5% | 4.6% | 3.8% |
| 1 | 10% | 1.25 | 1.28 | 9.6% | 9.2% | 9.2% | 8.4% |
| 1 | 20% | 0.82 | 0.84 | 19.1% | 18.8% | 18.9% | 18.4% |
| 2 | 5% | 1.09 | 1.16 | 5.0% | 5.5% | 4.8% | 4.6% |
| 2 | 10% | 0.86 | 0.91 | 9.8% | 10.2% | 9.7% | 9.5% |
| 2 | 20% | 0.55 | 0.60 | 19.5% | 19.8% | 19.3% | 19.7% |
| 3 | 5% | 0.92 | 0.95 | 4.4% | 4.5% | 4.6% | 4.1% |
| 3 | 10% | 0.71 | 0.74 | 9.1% | 9.8% | 9.0% | 9.2% |
| 3 | 20% | 0.45 | 0.49 | 19.1% | 20.2% | 20.4% | 20.1% |
| 5 | 5% | 0.71 | 0.74 | 4.4% | 4.7% | 4.0% | 4.2% |
| 5 | 10% | 0.55 | 0.57 | 9.0% | 9.5% | 8.9% | 8.8% |
| 5 | 20% | 0.35 | 0.38 | 19.1% | 19.5% | 18.8% | 19.2% |

#### What each length of sample can find

**No sample of five years or less finds half the backtest's edge four times in five.** Half is a Sharpe ratio of 0.47, and the smallest edge a five-year sample finds that often is 0.74, at a level of 20 percent. At the backtest's own edge, two years at 20 percent finds it 72 percent of the time. A real edge half that size passes the same sample 44 percent of the time.

**Table:** How often a strategy with an edge passes, by the length of the sample

| Years | Level | Bar | Backtest's edge | The same, no retiring limit | Half the edge | Smallest edge found 80% of the time |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | 5% | 1.60 | 24% | 24% | 11% | 2.39 |
| 1 | 10% | 1.25 | 36% | 36% | 20% | 2.04 |
| 1 | 20% | 0.82 | 55% | 55% | 34% | 1.62 |
| 2 | 5% | 1.09 | 41% | 41% | 17% | 1.63 |
| 2 | 10% | 0.86 | 55% | 55% | 28% | 1.41 |
| 2 | 20% | 0.55 | 72% | 72% | 44% | 1.10 |
| 3 | 5% | 0.92 | 50% | 50% | 19% | 1.39 |
| 3 | 10% | 0.71 | 66% | 66% | 31% | 1.18 |
| 3 | 20% | 0.45 | 81% | 82% | 50% | 0.93 |
| 5 | 5% | 0.71 | 71% | 72% | 27% | 1.07 |
| 5 | 10% | 0.55 | 82% | 83% | 41% | 0.92 |
| 5 | 20% | 0.35 | 91% | 92% | 59% | 0.74 |

The four choices on [#41](https://github.com/l3a0/ithildin-runtime/issues/41) came from the normal approximation. The simulation agrees with each to within three points.

**Table:** The four choices the board has, from the simulation

| Level | Power wanted | Years | Bar | Backtest's edge | Half the edge | Smallest edge found at the power wanted |
| --- | --- | --- | --- | --- | --- | --- |
| 5% | 80% | 6.7 | 0.61 | 81% | 33% | 0.93 |
| 10% | 80% | 4.9 | 0.55 | 82% | 41% | 0.92 |
| 10% | 70% | 3.5 | 0.66 | 71% | 35% | 0.94 |
| 20% | 70% | 2 | 0.55 | 72% | 44% | 0.90 |

The strategy opens 1.10 positions a month. A sample that ends at its lower bound on trades has the same power as one that ends on its sessions, to within two points.

**Table:** Samples that end at the lower bound on trades

| Years | Level | Least trades | Months to reach it, median | Months, 5th to 95th percentile | Backtest's edge | Half the edge |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | 5% | 13 | 12 | 9 to 14 | 24% | 11% |
| 1 | 10% | 13 | 12 | 9 to 14 | 37% | 20% |
| 1 | 20% | 13 | 12 | 9 to 14 | 54% | 34% |
| 2 | 5% | 26 | 24 | 20 to 27 | 41% | 17% |
| 2 | 10% | 26 | 24 | 20 to 27 | 55% | 27% |
| 2 | 20% | 26 | 24 | 20 to 27 | 72% | 45% |
| 3 | 5% | 39 | 35 | 31 to 40 | 52% | 21% |
| 3 | 10% | 39 | 35 | 31 to 40 | 67% | 33% |
| 3 | 20% | 39 | 35 | 31 to 40 | 82% | 51% |
| 5 | 5% | 65 | 59 | 53 to 65 | 71% | 28% |
| 5 | 10% | 65 | 59 | 53 to 65 | 83% | 42% |
| 5 | 20% | 65 | 59 | 53 to 65 | 91% | 59% |
| 6.7 | 5% | 88 | 80 | 73 to 87 | 81% | 34% |
| 4.9 | 10% | 64 | 58 | 52 to 64 | 82% | 42% |
| 3.5 | 10% | 46 | 42 | 37 to 47 | 72% | 35% |

#### Under the two worse assumptions

The bars and the retiring limit are the ones above.

**Table:** How often each run passes the same bar under the two worse assumptions

| Years | Level | Late: no edge | Late: its own edge | Late: half of it | Cost: no edge | Cost: its own edge | Cost: half of it |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | 5% | 5% | 28% | 14% | 4% | 21% | 10% |
| 1 | 10% | 10% | 41% | 23% | 8% | 32% | 18% |
| 1 | 20% | 19% | 58% | 38% | 16% | 50% | 32% |
| 2 | 5% | 5% | 45% | 20% | 4% | 35% | 15% |
| 2 | 10% | 10% | 58% | 31% | 8% | 49% | 25% |
| 2 | 20% | 20% | 74% | 47% | 16% | 67% | 41% |
| 3 | 5% | 4% | 55% | 23% | 3% | 43% | 17% |
| 3 | 10% | 9% | 68% | 35% | 7% | 59% | 28% |
| 3 | 20% | 19% | 81% | 52% | 15% | 76% | 46% |
| 5 | 5% | 4% | 72% | 31% | 3% | 62% | 23% |
| 5 | 10% | 9% | 81% | 44% | 6% | 75% | 36% |
| 5 | 20% | 19% | 89% | 58% | 14% | 86% | 54% |

#### The retiring limit

The rule picks 45 percent of G, which is $4,471. It retires a strategy with the backtest's edge in 3.3 percent of runs over five years, one with half the edge in 16.3 percent, and one with no edge in 60.9 percent. The live check marks a position 20 minutes before the close, so it widens by 2 percent of G, to 47 percent, or $4,670.

In one year the limit retires a strategy with no edge in 3.8 percent of runs. So it bounds a slow loss over years and says little within the first one.

**Table:** How often each limit retires a strategy, by its true edge

| Limit, share of G | Backtest's edge, 1 year | 5 years | Half the edge, 1 year | 5 years | No edge, 1 year | 5 years |
| --- | --- | --- | --- | --- | --- | --- |
| 10% | 81.7% | 100.0% | 88.4% | 100.0% | 95.3% | 100.0% |
| 15% | 42.0% | 95.4% | 56.0% | 99.1% | 77.0% | 100.0% |
| 20% | 17.3% | 72.2% | 29.8% | 90.8% | 53.6% | 99.3% |
| 25% | 6.6% | 43.8% | 14.4% | 73.0% | 34.6% | 96.3% |
| 30% | 2.4% | 23.7% | 6.3% | 52.9% | 21.7% | 89.4% |
| 35% | 0.9% | 12.7% | 2.6% | 36.7% | 12.7% | 80.8% |
| 40% | 0.2% | 6.5% | 1.1% | 24.6% | 7.2% | 70.8% |
| 45% | 0.0% | 3.3% | 0.3% | 16.3% | 3.8% | 60.9% |
| 50% | 0.0% | 1.6% | 0.1% | 10.4% | 2.0% | 51.3% |
| 55% | 0.0% | 0.7% | 0.0% | 6.8% | 0.9% | 42.4% |
| 60% | 0.0% | 0.4% | 0.0% | 4.3% | 0.4% | 34.6% |
| 65% | 0.0% | 0.2% | 0.0% | 2.5% | 0.2% | 28.3% |
| 70% | 0.0% | 0.1% | 0.0% | 1.6% | 0.1% | 22.7% |
| 75% | 0.0% | 0.1% | 0.0% | 1.0% | 0.0% | 18.2% |
| 80% | 0.0% | 0.0% | 0.0% | 0.6% | 0.0% | 14.1% |
| 85% | 0.0% | 0.0% | 0.0% | 0.4% | 0.0% | 11.0% |
| 90% | 0.0% | 0.0% | 0.0% | 0.2% | 0.0% | 8.5% |
| 95% | 0.0% | 0.0% | 0.0% | 0.1% | 0.0% | 6.6% |
| 100% | 0.0% | 0.0% | 0.0% | 0.1% | 0.0% | 5.0% |

#### The falls and streaks to expect

**Table:** The deepest fall and the longest losing streak to expect

| Years | Deepest fall, share of G | Losing positions in a row |
| --- | --- | --- |
| 1 | 7% to 33% | 1 to 6 |
| 2 | 11% to 44% | 2 to 7 |
| 3 | 13% to 51% | 2 to 8 |
| 5 | 15% to 61% | 2 to 8 |

#### The link between GLD and USO

**No link was shown.** The statistic is −1.51 against a critical value of −3.34 at the 5 percent level, with a p-value of 0.76. The gap between the two takes 215 sessions to close half of a stretch, while a position is held 14 sessions at the median and 40 at most. So the positions do not wait for that gap to close.

This is the second test known on this pair and these years. The first, in the sibling repository, found no link either. How many Chan ran is unknown.

By rule 7 the failure stops nothing, and the specification says it. These are the words the research supports.

1. **What it bets on.** The spread `USO − h·GLD`, with `h` fitted over 20 sessions, comes back to its own 20-session average within days after it moves more than one standard deviation away.
2. **Why it might hold.** No mechanism was tested. The backtest is the only evidence, and it goes when the windows move by five sessions.
3. **When it loses.** When gold and oil part and keep parting, so the spread's average follows it instead of the spread coming back. The sign expected then is a loss.
4. **What else it holds.** USO sells each month's oil contract to buy the next, so a position in it earns or pays that roll beside oil's own moves.
5. **How a position ends.** The z-score crosses zero. Nothing bounds how long that takes.

#### The reading that would show a break

The range is 1 to 40 decisions in a row on one side of the average. It comes from 496 sessions before 2008-07-14, whose largest count was 39.

1. **False alarms.** None in the 737 sessions after the first break period, less the second.
2. **In the breaks.** The largest count was 24 in the first and 32 in the second. So the reading would have raised no alarm in either.
3. **What follows a reading outside the range** was not measured, because no session was outside it.
4. **One reading was tried**, and the events of 2020 are not measured.

So this window gives no evidence on whether a reading outside its range should stop new entries.

#### The two gaps to the close

The assumed spread of the 20-minute move is 0.44 percent for GLD and 0.75 percent for USO. The gap the cost terms assume is 0.0026 percent for GLD and 0.014 percent for USO. Even five years of positions finds only an average gap more than ten times either one.

**Table:** The smallest average gap to the close found 80% of the time, as a share of the price

| Years | Days counted | GLD | USO |
| --- | --- | --- | --- |
| 1 | 26 | 0.25% | 0.43% |
| 2 | 52 | 0.18% | 0.30% |
| 3 | 78 | 0.14% | 0.24% |
| 5 | 130 | 0.11% | 0.19% |

#### The control on false discoveries

The first test's level is below the batch rate under every control. LOND and LORD++ both use the sequence published for LORD in 2018. No published sequence gives a first level of 20 percent at any batch rate below 100 percent. With half the weight on the first test, LOND needs a batch rate of 40 percent, LORD++ 80 percent, and SAFFRON cannot reach it.

**Table:** The level each control gives the first test, and the batch rate a first level needs

| Control and sequence | Batch rate 10% | Batch rate 20% | Batch rate 30% | Batch rate 50% | Rate for a first level of 5% | Rate for a first level of 10% | Rate for a first level of 20% |
| --- | --- | --- | --- | --- | --- | --- | --- |
| LOND, published | 0.5% | 1.1% | 1.6% | 2.7% | 91% | none below 100% | none below 100% |
| LOND, half first | 5.0% | 10.0% | 15.0% | 25.0% | 10% | 20% | 40% |
| LORD++, published | 0.3% | 0.5% | 0.8% | 1.4% | none below 100% | none below 100% | none below 100% |
| LORD++, half first | 2.5% | 5.0% | 7.5% | 12.5% | 20% | 40% | 80% |
| SAFFRON, published | 1.1% | 2.2% | 3.3% | 5.5% | 46% | 91% | none below 100% |
| SAFFRON, half first | 1.2% | 2.5% | 3.8% | 6.2% | 40% | 80% | none below 100% |

**Table:** The second test's level at a batch rate of 30%

| Control and sequence | First test | After a pass | After a failure |
| --- | --- | --- | --- |
| LOND, published | 1.6% | 0.7% | 0.4% |
| LOND, half first | 15.0% | 15.0% | 7.5% |
| LORD++, published | 0.8% | 1.0% | 0.2% |
| LORD++, half first | 7.5% | 11.2% | 3.8% |
| SAFFRON, published | 3.3% | 6.6% | 1.1% |
| SAFFRON, half first | 3.8% | 7.5% | 1.9% |

### The variants tried

At least 18 variants of this strategy have been run on these years. The sibling repository's Entry 21 ran six forms of the signal, and its Entry 26 ran the band, a second divisor and two delays. This entry ran the late run, the higher cost and six neighbours. How many Chan ran while choosing the rule is unknown, so the true count is unknown.
