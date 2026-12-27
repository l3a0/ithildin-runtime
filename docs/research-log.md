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

### What these figures cannot hold

1. **The costs are of late 2026 and January 2027**, charged on every year from 2006. The largest part is the gap from the midpoint to the fill. It is assumed from quotes, and no fill has measured it.
2. **Holding overnight is not charged.** The borrow fee, the interest and what the short proceeds earn are unknown, not zero.
3. **Each trade fills at the close its signal read**, a price no live order reaches. The late run bounds that from one side only.
4. **Shares are cut to a billionth**, as in the replication, where paper trades whole ones.
5. **Pieces are joined as if they were independent**, so a run of bad positions that belong to one market event is broken up.

### The figures

None has been computed yet. They follow in a later commit.
