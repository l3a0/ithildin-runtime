# Research log

This page records what the platform's research tried, what came out, and what was written down before each result was seen. A result found by looking at data is exploratory. It can stop an idea or justify a closer look, and it never supports a strategy. The [research pins](../CLAUDE.md#research-pins) say why.

Each entry has two parts. Its rules come first and are committed before any figure they govern is computed. Its figures come after, each worked out by seeded code under `research/` and held by a test.

## Contents

- [Entry 1: what a first sample of chan_bollinger could show](#entry-1-what-a-first-sample-of-chan_bollinger-could-show)
  - [What has to be chosen, and where each answer is](#what-has-to-be-chosen-and-where-each-answer-is)
  - [What was known when the rules were written](#what-was-known-when-the-rules-were-written)
  - [The data](#the-data)
  - [Rule 1: the measure and the pass rule](#rule-1-the-measure-and-the-pass-rule)
  - [Rule 2: a strategy with no edge](#rule-2-a-strategy-with-no-edge)
  - [Rule 3: a strategy with an edge](#rule-3-a-strategy-with-an-edge)
  - [Rule 4: two worse assumptions, and no timing](#rule-4-two-worse-assumptions-and-no-timing)
  - [Rule 5: the retiring limit](#rule-5-the-retiring-limit)
  - [Rule 6: the falls and losing streaks to expect](#rule-6-the-falls-and-losing-streaks-to-expect)
  - [Rule 7: the test of the link](#rule-7-the-test-of-the-link)
  - [Rule 8: the reading that would show a break](#rule-8-the-reading-that-would-show-a-break)
  - [Rule 9: the two gaps to the close](#rule-9-the-two-gaps-to-the-close)
  - [Rule 10: the control on false discoveries](#rule-10-the-control-on-false-discoveries)
  - [Rules added in review, 2026-12-27](#rules-added-in-review-2026-12-27)
  - [What these figures cannot hold](#what-these-figures-cannot-hold)
  - [The figures](#the-figures)
  - [The variants tried](#the-variants-tried)
- [Entry 2: the one test of chan_bollinger on 2012 to 2026](#entry-2-the-one-test-of-chan_bollinger-on-2012-to-2026)
  - [How the test was run](#how-the-test-was-run)
  - [The outcome](#the-outcome)
  - [What the result says, and what it does not](#what-the-result-says-and-what-it-does-not)
  - [Where the strategy did not simply trade](#where-the-strategy-did-not-simply-trade)
  - [What these figures leave out](#what-these-figures-leave-out)

## Entry 1: what a first sample of chan_bollinger could show

`chan_bollinger` trades the price spread between GLD, a fund that holds gold, and USO, a fund that holds oil futures. The board has to choose how long its first registered sample on paper runs and how sure its answer has to be. This entry works out what each choice buys, from the strategy's own past results. [#916](https://github.com/l3a0/ithildin-runtime/issues/916) holds the scope, and [#41](https://github.com/l3a0/ithildin-runtime/issues/41) the four pairs of level and power the board was first given.

**The strategy is retired, so this sample never opens.** It failed the one test on later years, as [Entry 2](#entry-2-the-one-test-of-chan_bollinger-on-2012-to-2026) says. Apart from this note and a link to Entry 2 further down, this entry stands as it was written before that test. The choices it puts to the board now wait for another strategy's figures.

**Every figure in this entry is exploratory.** The rule comes from Ernest Chan's *Algorithmic Trading* (Wiley, 2013), Example 3.2. He chose it and its 20-session lookback on these same years, so the strategy's result here is flattered by that choice. The pair is hand-picked too. The settings are in [`chan_bollinger.toml`](../src/ithildinruntime/strategies/chan_bollinger.toml).

### What has to be chosen, and where each answer is

A sample is a stretch of paper trading whose length and pass mark are written down before it opens. A strategy with a real edge can still have a bad two years, and one with none can have a good two. So each choice below trades years of paper against how often the sample is wrong. The board rules on the first and the fourth, and the owner on the fifth, as [#41](https://github.com/l3a0/ithildin-runtime/issues/41) lists them. The registration, [#917](https://github.com/l3a0/ithildin-runtime/issues/917), writes the second and the third.

1. **How long the sample runs, and its level.** The level is how often a strategy with no edge may pass. [What each length of sample can find](#what-each-length-of-sample-can-find) gives how often a real edge passes, which is the sample's power, at each length and level.
2. **How many trades it needs.** [Whether a sample trades enough](#whether-a-sample-trades-enough) shows how often a sample closes too few positions to get a verdict.
3. **How large a fall switches the strategy off.** [The retiring limit](#the-retiring-limit) shows how often each limit switches off a good strategy and a bad one, and [The falls and streaks to expect](#the-falls-and-streaks-to-expect) what falls are ordinary.
4. **How many false passes the platform accepts across all its samples.** [The control on false discoveries](#the-control-on-false-discoveries) gives the rate that each level asks for.
5. **Whether a sign that the idea has broken stops new entries.** [The reading that would show a break](#the-reading-that-would-show-a-break) says what past data shows, which is little.

[The result rests on the 20-session windows](#the-result-rests-on-the-20-session-windows) bears on all five, because it says how far to trust the edge they start from.

### What was known when the rules were written

These were already in the repository or on its issues. No rule below was written blind to them.

1. The strategy's Sharpe ratio, its yearly average result over its yearly spread, is 0.9647 before any cost over 1,480 sessions. A strategy with no edge has a ratio of zero.
2. It decided on 1,461 sessions and held a position after 1,146 of them. It held 77 positions, for 14 sessions at the median and 40 at most, with the last still open. A position runs from flat to flat, and a move straight from long to short stays inside one.
3. Its worst day lost 6.6 percent of G, the $9,936 gross that each position is sized to.
4. A sibling repository, [quantitative-trading](https://github.com/l3a0/quantitative-trading), tested the link between GLD and USO on these years in its Entry 29 and found none, even at the 90 percent level.
5. The same repository's Entry 26 found a Sharpe ratio of 1.016 with each trade one close late, and 0.564 with each two closes late, both before cost.

### The data

Every figure reads the daily closes of GLD and USO from 2006-04-26 to 2012-04-09, in the two files that quantitative-trading saved from Chan's own data. Nothing here reads either price after 2012-04-09. [#922](https://github.com/l3a0/ithildin-runtime/issues/922) reads the later years once, after this entry has fixed the measure, the null and every range.

1. **The files** are `gld.csv` and `uso.csv` at quantitative-trading's commit `19aadbe`. `tests/support/lake.py` pins each by its SHA-256, and `figures.json` repeats both.
2. **They can carry later corrections.** Their prices are adjusted for splits and distributions, and Chan saved them on 2012-04-10. So a price of 2006 can hold a correction made up to that day.
3. **The source does not say whether a close is the closing auction's price**, which is the price an order at the close would get. The platform reads both files as official closes, consolidated across venues. That is [a ruling](../src/ithildinruntime/data/price_kinds.csv) and not the source's own word.
4. **No session was halted or flagged.** The platform's checks for a wrong price, at the tracked lookback of 60 sessions and multiple of 10, pass every bar of both funds. A smaller error than they catch passes here as a real move. The multiple of 10 was itself [set after these moves were seen](design.md#what-the-spike-multiple-is-measured-against).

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

A paper order goes out 20 minutes before the close, and Alpaca's paper account fills it in the last seconds before the close, as [How each mode fills a market-on-close order](architecture/09-decisions.md#how-each-mode-fills-a-market-on-close-order) says. So each fill sits near the official close the backtest used, while the midpoint each decision read sits 20 minutes from it.

1. **The null** for each gap is that it averages zero. A gap is signed so that a positive one cost the order, as a share of the price.
2. **The test** is a two-sided t-test at the 5 percent level, over the days on which a position opens or closes, one for each leg. Those days are counted as independent, two to a position.
3. **The figure** is the smallest average gap found 80 percent of the time in each size of sample, beside the gap the cost terms assume. The daily spread of the 20-minute move is rule 5's assumption applied to each leg's own changes, for both gaps, because no price inside a session was recorded.

### Rule 10: the control on false discoveries

A batch of tests needs a control on the share of its passes that are false. An online control sets each test's level as the tests arrive, before the size of the batch is known. Three are compared: LOND, by Javanmard and Montanari (2015), LORD++, by Ramdas and others (2017), and SAFFRON, by Ramdas and others (2018).

1. The level each gives the first test is worked out for batch rates of 10, 20, 30 and 50 percent, with the sequence each paper publishes and with a sequence that gives half its weight to the first test. LORD++ and SAFFRON start with half the wealth they are allowed, and SAFFRON's threshold is 0.5.
2. The batch rate each needs for a first level of 5, 10 and 20 percent is worked out the same way, or stated as none below 100 percent.
3. The second test's level is shown after a first pass and after a first failure, at a batch rate of 30 percent.

### Rules added in review, 2026-12-27

The first review round found four gaps and four errors in the rules above. The rules above stand as they were committed, and this section says what changes. The additions were committed before this repository's code computed their figures. They were not written blind, because a reviewer had already worked out the first, the second and the fourth in code of its own. Their commit reached GitHub in one push with the figures, so only the commits show the order.

1. **The drift a sample keeps.** The measure reads what the strategy earned, so a sample keeps whatever its legs' drift paid to the direction the positions lean. The bar comes from changes with that drift taken out. Rule 2's runs are repeated with each leg's average change of 2006 to 2012 added back, and again with its sign reversed. The figure is how often each passes the bar, in every size of rule 3 and in the one-time test below.
2. **Whether a sample reaches its lower bound on trades.** The bound is the average count for the length, so many samples close fewer positions than that. The figures are the share of rule 3's runs, at the backtest's edge, that close at least the bound's count within the length, and the share that do so and pass.
3. **The size of the one-time test.** [#922](https://github.com/l3a0/ithildin-runtime/issues/922) tests the strategy once on later years, over the 3,563 sessions from 2012-07-03 to 2026-09-03, at a level of 5 percent. That count comes from the exchange's calendar, and no price of those years is read. Its bar, its rate with no edge and its power at the backtest's edge and at half of it are worked out as in rules 2 and 3. No retiring limit applies, because a test on past data stops for nothing.
4. **How the profit was spread.** The hit rate stands beside the share of the total result that the five best positions made, and the longest run of sessions below an earlier high.

These corrections apply to the text above.

1. **The link tests known.** Three earlier runs are known, not one. quantitative-trading's [Entry 21](https://github.com/l3a0/quantitative-trading/blob/19aadbeb9730bf34f724af5688669b6bc208d136/docs/replication-log.md#entry-21-price-spread-log-price-spread-and-ratio-chans-algorithmic-trading) ran the test of rule 7 with each leg in turn on the left, and its [Entry 29](https://github.com/l3a0/quantitative-trading/blob/19aadbeb9730bf34f724af5688669b6bc208d136/docs/replication-log.md#entry-29-gld-gdx-and-uso-around-july-2008-chans-algorithmic-trading) ran another kind. Entry 21 had already published the answer to rule 7's own form, −1.5150. So rule 7 repeats a known result, and it was not written blind to it.
2. **The p-value of rule 2 is not quoted.** Chan picked these settings after trying others, and nobody knows how many. design.md lets a pick with an unknown count of tries [quote no p-value](design.md#a-backtest-is-judged-against-its-position-bias-and-a-significance-test-is-built-where-its-null-holds). The function that works one out stays, because rule 2's three checks run it.
3. **The later years have been read by others.** Rule 8 calls them years not read, and this entry reads none of them. [`held_out.toml`](../src/ithildinruntime/data/held_out.toml) lists the reads that are known. One worked out this pair's z-scores over all of them on 2026-11-24, and a break reading counts those same z-scores. Another set G, the gross each position is sized to.
4. **The two windows moved together.** Rule 4 calls each setting moved alone, yet its first two neighbours move the hedge's window and the band's window as one. So they cannot say which window matters.
5. **More lengths are shown.** Rule 5 names spans of 1 and 5 years, and rule 6 lengths of 1, 2, 3 and 5. The tables for rules 5 and 6 also show the lengths of [#41](https://github.com/l3a0/ithildin-runtime/issues/41)'s choices, up to 6.7 years. This was decided after the figures were seen, and no bar or limit rests on it.

### What these figures cannot hold

1. **The costs are of late 2026 and January 2027**, charged on every year from 2006. The largest and least certain part is the gap from the midpoint to the fill. Opening and closing $9,936 of the pair in equal legs costs about $1.87, of which about $1.65 is that gap and $0.22 is fees. It is assumed from quotes, and no fill has measured it. In all, the cost is about 0.035 percent of G for each of the 77 positions, or 0.023 percent counting only the orders that open, reverse or close one. Nearly all the rest is the daily resizing of a held position.
2. **Holding overnight is not charged.** Five things are unknown, not zero: whether either fund can be borrowed, the fee for borrowing it, what the short proceeds earn, the interest on a debit balance, and what a distribution costs.
3. **Each trade fills at the close its signal read**, a price no live order reaches. The late run bounds that from one side only.
4. **Shares are cut to a billionth**, as in the replication, where paper trades whole ones.
5. **Pieces are joined as if they were independent**, so a run of bad positions that belong to one market event is broken up.
6. **Random entries were not run.** So nothing here compares the strategy's entries, or its share of winning positions, with entries drawn at random under the same exits. The strategy with no edge in rule 2 stands in for that only in part, because it keeps the real positions and scrambles the market.

### The figures

`python -m research.chan_bollinger` works every figure out again, and `tests/test_research_figures.py` holds each one and each table below. G, the gross each position is sized to, is $9,936. Every figure here is exploratory.

The checks of rules 2 and 7 on cases whose answer is known all passed. `tests/test_research_luck.py` and `tests/test_research_rules.py` hold them.

#### What the backtest earned

1. **The edge.** After cost the strategy's Sharpe ratio is 0.95 over 1,461 sessions, with a standard error of 0.40. The 90 percent interval from resampled positions runs from 0.33 to 1.59. It allows for no choice of settings.
2. **The result.** It earned 17.9 percent of G a year, with a yearly spread of 19.0 percent. The costs came to 0.47 percent of G a year. Its deepest fall was 23 percent of G, and it once spent 251 sessions below an earlier high.
3. **The positions.** 46 of 77 made money. The average win was 4.4 percent of G and the average loss 3.1 percent. The five best positions made 64 percent of the whole result.
4. **How many results that is.** The count of 77 runs from flat to flat, and the last position is still open. The simulations treat each one as independent of the others, which nothing here shows.
5. **No p-value is quoted.** Nobody knows how many settings Chan tried, so nobody can say how surprising the best one is.
6. **The two legs.** After most decisions one fund is held long and the other short. But on 272 of the 1,146 decisions that left a position open, both were held the same way, because the fitted hedge had changed sign.

#### The result rests on the 20-session windows

**Moving both windows by five sessions removes the edge.** At 15 sessions the Sharpe ratio is −0.20, and at 25 it is 0.07. [design.md](design.md#a-search-is-written-down-before-it-runs-and-a-setting-is-chosen-with-its-neighbours) asks for a setting that sits among good neighbours, because a lone peak is more likely an accident of the sample. Chan calls 20 near-optimal with the benefit of hindsight.

The interval above and every power figure below take 20 as given, so each reads better than the evidence is. Neither window was moved alone. The entry and the exit are not like this. Each moves the ratio by less than 0.2.

The strategy works out what it holds from past z-scores. On 36 decisions the run at 25 sessions found no entry or exit within the 60 sessions the platform reads, so the platform would have halted there. This run was let read back up to 250 sessions instead.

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

**The result does not come from the direction the positions lean.** The average signed exposure is −20 percent of G in GLD and −5 percent in USO, while GLD rose 20 percent a year on average and USO fell 2 percent. Held with no timing, that exposure loses 3.8 percent of G a year.

**One session of delay does no harm here.** Trading one session late earns slightly more, not less.

**Costs five times higher leave a ratio of 0.85.** They take 2.35 percent of G a year, 1.88 percent more than the tracked ones. A cost of holding overnight would have to reach about that size to do the same.

#### How often a strategy with no edge passes

The bar is the Sharpe ratio a sample has to reach. It is set so that a strategy with no edge reaches it about as often as the level says.

The bar sits a little below the one the normal approximation gives. That approximation treats each day's result as an independent draw from a bell curve. Costs pull a strategy with no edge below zero, which accounts for about 0.02 of the difference. Changing the length of the blocks, or drawing pieces instead, moves the rate by less than 1.5 points.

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
| 6.7 | 5% | 0.61 | 0.64 | 4.3% | 4.7% | 4.6% | 4.4% |
| 4.9 | 10% | 0.55 | 0.58 | 9.8% | 9.4% | 9.3% | 9.2% |
| 3.5 | 10% | 0.66 | 0.69 | 9.1% | 9.7% | 9.1% | 9.1% |

**The rate holds only where the drift is gone, and a real sample keeps its drift.** On average the positions leaned short of GLD, which rose. So drift like that of 2006 to 2012 costs a strategy with no edge, and drift the other way pays it. At two years and a level of 20 percent, a strategy with no edge passes 13 percent of the time if the drift of 2006 to 2012 comes back, and 29 percent if it reverses. A measure that takes the drift out of the sample would close that gap. Whether to use one is a choice for the registration, [#917](https://github.com/l3a0/ithildin-runtime/issues/917).

**Table:** How often a strategy with no edge passes when its legs drift

| Years | Level | No drift | Drift of 2006 to 2012 | The same drift reversed |
| --- | --- | --- | --- | --- |
| 1 | 5% | 4.9% | 3.1% | 7.3% |
| 1 | 10% | 9.6% | 6.5% | 13.2% |
| 1 | 20% | 19.1% | 13.9% | 25.2% |
| 2 | 5% | 5.0% | 2.7% | 8.9% |
| 2 | 10% | 9.8% | 5.6% | 15.5% |
| 2 | 20% | 19.5% | 13.1% | 28.9% |
| 3 | 5% | 4.4% | 2.0% | 8.6% |
| 3 | 10% | 9.1% | 4.8% | 15.7% |
| 3 | 20% | 19.1% | 11.2% | 30.3% |
| 5 | 5% | 4.4% | 1.5% | 10.2% |
| 5 | 10% | 9.0% | 4.0% | 18.5% |
| 5 | 20% | 19.1% | 9.4% | 33.4% |
| 6.7 | 5% | 4.3% | 1.4% | 11.2% |
| 4.9 | 10% | 9.8% | 4.5% | 19.4% |
| 3.5 | 10% | 9.1% | 4.3% | 16.8% |
| 14.1, the one test | 5% | 4.8% | 0.9% | 17.4% |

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

**Table:** The four pairs of level and power first given, from the simulation

| Level | Power wanted | Years | Bar | Backtest's edge | The same, no retiring limit | Half the edge | Smallest edge found at the power wanted |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 5% | 80% | 6.7 | 0.61 | 81% | 83% | 33% | 0.93 |
| 10% | 80% | 4.9 | 0.55 | 82% | 82% | 41% | 0.92 |
| 10% | 70% | 3.5 | 0.66 | 71% | 71% | 35% | 0.94 |
| 20% | 70% | 2 | 0.55 | 72% | 72% | 44% | 0.90 |

#### Whether a sample trades enough

A registration names a lower bound on trades, and [a sample that ends below it gets no verdict](design.md#a-strategy-is-judged-over-a-sample-and-runs-unchanged-through-it). The strategy opens 1.10 positions a month, which is 76 whole positions over 1,455 sessions. The bound here is that average times the length, so it sits near the middle of what samples do.

**Only 53 to 60 percent of samples close that many positions in their own length.** So at two years and 20 percent, a strategy with the backtest's edge passes with enough trades 40 percent of the time, against 72 percent if the bound did not count.

**Table:** How many samples close enough positions, and how often those pass

| Years | Level | Least trades | Samples that close them in time | Backtest's edge, passes with enough trades | Half the edge, the same |
| --- | --- | --- | --- | --- | --- |
| 1 | 5% | 13 | 59% | 12% | 5% |
| 1 | 10% | 13 | 59% | 19% | 10% |
| 1 | 20% | 13 | 59% | 29% | 18% |
| 2 | 5% | 26 | 59% | 21% | 8% |
| 2 | 10% | 26 | 59% | 30% | 14% |
| 2 | 20% | 26 | 59% | 40% | 23% |
| 3 | 5% | 39 | 59% | 27% | 10% |
| 3 | 10% | 39 | 59% | 36% | 16% |
| 3 | 20% | 39 | 59% | 46% | 27% |
| 5 | 5% | 65 | 60% | 41% | 14% |
| 5 | 10% | 65 | 60% | 47% | 22% |
| 5 | 20% | 65 | 60% | 54% | 33% |
| 6.7 | 5% | 88 | 53% | 41% | 16% |
| 4.9 | 10% | 64 | 57% | 45% | 21% |
| 3.5 | 10% | 46 | 54% | 36% | 16% |

Two choices avoid that loss, and each has a price. A lower bound lets more samples count and rests the verdict on fewer trades. A longer span lets a slow sample run on until it reaches the bound. A sample that runs until it reaches this bound has the same power as one that ends on its sessions, to within two points. The two-year bound of 26 positions takes 20 to 27 months in nine samples out of ten.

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

The bars are the ones above, and the retiring limit is [the one below](#the-retiring-limit). Trading one session late changes little. At five times the cost, two years at 20 percent finds the run's own edge 67 percent of the time, against 72 percent at the tracked costs.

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
| 6.7 | 5% | 4% | 80% | 36% | 3% | 73% | 28% |
| 4.9 | 10% | 10% | 82% | 44% | 7% | 75% | 37% |
| 3.5 | 10% | 9% | 72% | 38% | 6% | 63% | 31% |

#### The one test on later years

[#922](https://github.com/l3a0/ithildin-runtime/issues/922) runs the strategy once on 2012 to 2026, about 14.1 years, at a level of 5 percent. Its bar is a Sharpe ratio of 0.40. [Entry 2](#entry-2-the-one-test-of-chan_bollinger-on-2012-to-2026) holds what it found.

1. **With the backtest's edge**, it passes 99 percent of the time.
2. **With half of it**, it passes 60 percent of the time. So a real edge half the backtest's size fails about 4 times in 10.
3. **With no edge**, it passes 5 percent of the time. If the drift of 2006 to 2012 comes back that is 1 percent, and 17 percent if it reverses.

#### The retiring limit

The retiring limit is the fall from the strategy's peak at which it is switched off for good. Rule 5 takes the smallest limit that switches off a strategy with the backtest's edge in at most 5 percent of five-year runs.

The rule picks 45 percent of G, which is $4,471. It retires a strategy with the backtest's edge in 3.3 percent of runs over five years, one with half the edge in 16.3 percent, and one with no edge in 60.9 percent. The live check marks a position 20 minutes before the close, so it widens by 2 percent of G, to 47 percent, or $4,670.

In one year the limit retires a strategy with no edge in 3.8 percent of runs. So it bounds a slow loss over years and says little within the first one.

**Table:** How often each limit retires a strategy, by its true edge

| Limit, share of G | Backtest's edge, 1 year | 5 years | 6.7 years | Half the edge, 1 year | 5 years | 6.7 years | No edge, 1 year | 5 years | 6.7 years |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 10% | 81.7% | 100.0% | 100.0% | 88.4% | 100.0% | 100.0% | 95.3% | 100.0% | 100.0% |
| 15% | 42.0% | 95.4% | 98.6% | 56.0% | 99.1% | 99.9% | 77.0% | 100.0% | 100.0% |
| 20% | 17.3% | 72.2% | 82.8% | 29.8% | 90.8% | 96.3% | 53.6% | 99.3% | 99.9% |
| 25% | 6.6% | 43.8% | 54.8% | 14.4% | 73.0% | 83.5% | 34.6% | 96.3% | 98.8% |
| 30% | 2.4% | 23.7% | 31.1% | 6.3% | 52.9% | 64.3% | 21.7% | 89.4% | 95.2% |
| 35% | 0.9% | 12.7% | 17.2% | 2.6% | 36.7% | 47.4% | 12.7% | 80.8% | 89.3% |
| 40% | 0.2% | 6.5% | 9.0% | 1.1% | 24.6% | 33.6% | 7.2% | 70.8% | 81.5% |
| 45% | 0.0% | 3.3% | 4.7% | 0.3% | 16.3% | 23.1% | 3.8% | 60.9% | 72.8% |
| 50% | 0.0% | 1.6% | 2.5% | 0.1% | 10.4% | 15.9% | 2.0% | 51.3% | 64.5% |
| 55% | 0.0% | 0.7% | 1.1% | 0.0% | 6.8% | 10.4% | 0.9% | 42.4% | 56.1% |
| 60% | 0.0% | 0.4% | 0.7% | 0.0% | 4.3% | 7.2% | 0.4% | 34.6% | 48.4% |
| 65% | 0.0% | 0.2% | 0.4% | 0.0% | 2.5% | 4.6% | 0.2% | 28.3% | 41.7% |
| 70% | 0.0% | 0.1% | 0.2% | 0.0% | 1.6% | 3.0% | 0.1% | 22.7% | 35.2% |
| 75% | 0.0% | 0.1% | 0.1% | 0.0% | 1.0% | 2.0% | 0.0% | 18.2% | 29.4% |
| 80% | 0.0% | 0.0% | 0.1% | 0.0% | 0.6% | 1.3% | 0.0% | 14.1% | 24.5% |
| 85% | 0.0% | 0.0% | 0.1% | 0.0% | 0.4% | 0.9% | 0.0% | 11.0% | 20.4% |
| 90% | 0.0% | 0.0% | 0.0% | 0.0% | 0.2% | 0.6% | 0.0% | 8.5% | 16.6% |
| 95% | 0.0% | 0.0% | 0.0% | 0.0% | 0.1% | 0.4% | 0.0% | 6.6% | 13.3% |
| 100% | 0.0% | 0.0% | 0.0% | 0.0% | 0.1% | 0.2% | 0.0% | 5.0% | 10.8% |

#### The falls and streaks to expect

Each range runs from a good outcome to a bad one. The low end is what 5 percent of samples stay within if the backtest's edge is real. The high end is what 95 percent of samples stay within if only half of it is. The high end of the fall adds the 2 points of rule 5's widening.

No retiring limit applies in these runs. From three years on the high end is past the widened limit of 47 percent, so the limit would have retired those samples first.

**Table:** The deepest fall and the longest losing streak to expect

| Years | Deepest fall, share of G | Losing positions in a row |
| --- | --- | --- |
| 1 | 7% to 33% | 1 to 6 |
| 2 | 11% to 44% | 2 to 7 |
| 3 | 13% to 51% | 2 to 8 |
| 3.5 | 13% to 53% | 2 to 8 |
| 4.9 | 15% to 60% | 2 to 8 |
| 5 | 15% to 61% | 2 to 8 |
| 6.7 | 17% to 66% | 3 to 9 |

#### The link between GLD and USO

**No link was shown.** Two prices are linked, or cointegrated, when some fixed mix of them keeps returning to one level. The test's statistic is −1.51 against a critical value of −3.34 at the 5 percent level, and it would have to be below that value to show a link. Its p-value of 0.76 says that two unlinked prices give a statistic this low 76 percent of the time.

The gap between the two takes 215 sessions to close half of a stretch, while a position is held 14 sessions at the median and 40 at most. So the positions do not wait for that gap to close.

This repeats a known result. The sibling repository's Entry 21 ran the same test on the same prices and got the same −1.51, and at least two more tests came before this one. None found a link. How many Chan ran is unknown.

By rule 7 the failure stops nothing, and the specification says it. These are the words the research supports.

1. **What it bets on.** The spread `USO − h·GLD`, with `h` fitted over 20 sessions, comes back to its own 20-session average after it moves more than one standard deviation away. Positions lasted 14 sessions at the median and 40 at most.
2. **Why it might hold.** No mechanism was tested. The backtest is the only evidence, and it goes when the windows move by five sessions.
3. **When it loses.** When gold and oil part and keep parting, so the spread's average follows it instead of the spread coming back. The sign expected then is a loss.
4. **What else it holds.** USO sells each month's oil contract to buy the next, so a position in it earns or pays that roll beside oil's own moves. When the fitted `h` is negative, as on 272 of the 1,146 decisions that left a position open, both funds are held the same way. The position then loses when both move against it.
5. **How a position ends.** The z-score crosses zero. Nothing bounds how long that takes.

#### The reading that would show a break

The reading counts how many decisions in a row the spread has stayed on one side of its average. The range is 1 to 40 decisions in a row. It comes from 496 sessions before 2008-07-14, whose largest count was 39.

1. **False alarms.** None in the 737 sessions after the first break period, less the second.
2. **In the breaks.** The largest count was 24 in the first and 32 in the second. So the reading would have raised no alarm in either.
3. **What follows a reading outside the range** was not measured, because no session was outside it.
4. **One reading was tried**, and this entry does not read the events of 2020.

So this window gives no evidence on whether a reading outside its range should stop new entries.

#### The two gaps to the close

The assumed spread of the 20-minute move is 0.44 percent for GLD and 0.75 percent for USO. The gap the cost terms assume is 0.0026 percent for GLD and 0.014 percent for USO. Even the longest sample finds only an average gap more than ten times either one.

**Table:** The smallest average gap to the close found 80% of the time, as a share of the price

| Years | Days counted | GLD | USO |
| --- | --- | --- | --- |
| 1 | 26 | 0.25% | 0.43% |
| 2 | 52 | 0.18% | 0.30% |
| 3 | 78 | 0.14% | 0.24% |
| 3.5 | 92 | 0.13% | 0.22% |
| 4.9 | 128 | 0.11% | 0.19% |
| 5 | 130 | 0.11% | 0.19% |
| 6.7 | 176 | 0.09% | 0.16% |

#### The control on false discoveries

The batch is every sample the platform ever judges. Its rate is the share of its passes allowed to be false. A control splits that rate across the tests as they arrive, by a fixed list of shares called a sequence. So the first test's level is always below the batch rate.

**The level the board picks for this sample therefore puts a floor under the batch rate.** The control and its sequence set how far above the floor the rate sits. For example, a first level of 20 percent under LOND asks for a batch rate of 40 percent, which allows 4 false passes in every 10.

1. **LOND**, by [Javanmard and Montanari (2015)](https://arxiv.org/abs/1502.06197), gives about half the batch rate to the first test with the sequence its authors chose.
2. **LORD++**, by [Ramdas and others (2017)](https://arxiv.org/abs/1710.00499), gives the first test less. With its published sequence, no batch rate below 100 percent gives a first level of even 5 percent. With half the weight on the first test, 20 percent needs a batch rate of 80 percent.
3. **SAFFRON**, by [Ramdas and others (2018)](https://arxiv.org/abs/1802.09098), gives no first level of 20 percent below a batch rate of 100 percent under either sequence.

**The last two also rest on rule 10's settings.** LORD++ and SAFFRON start with part of the level they are allowed to spend, and hold the rest back until the first pass. Rule 10 starts each with half, and sets SAFFRON's threshold at 0.5. A test whose p-value is at or below the threshold uses up none of the list of shares. Starting with all they may spend would halve every batch rate they need for a first level, and leave nothing held back. SAFFRON could then give a first level of 20 percent at a batch rate of 91 percent as published, or 80 percent with half its weight on the first test. LORD++ as published could give a first level of 5 percent at 91 percent.

**Each guarantee has a condition.** All three are proven where the p-values are independent. Two samples of strategies that trade the same market may not be. LOND has a published form for tests that depend on each other in any way, which divides each test's share by 1 + 1/2 + … + 1/n for the n-th test. The first test's level is the same in that form.

**Table:** The level each control gives the first test, and the batch rate a first level needs

| Control and sequence | Batch rate 10% | Batch rate 20% | Batch rate 30% | Batch rate 50% | Rate for a first level of 5% | Rate for a first level of 10% | Rate for a first level of 20% |
| --- | --- | --- | --- | --- | --- | --- | --- |
| LOND, published | 5.0% | 9.9% | 14.9% | 24.8% | 10% | 20% | 40% |
| LOND, half first | 5.0% | 10.0% | 15.0% | 25.0% | 10% | 20% | 40% |
| LORD++, published | 0.3% | 0.5% | 0.8% | 1.4% | none below 100% | none below 100% | none below 100% |
| LORD++, half first | 2.5% | 5.0% | 7.5% | 12.5% | 20% | 40% | 80% |
| SAFFRON, published | 1.1% | 2.2% | 3.3% | 5.5% | 46% | 91% | none below 100% |
| SAFFRON, half first | 1.2% | 2.5% | 3.8% | 6.2% | 40% | 80% | none below 100% |

**Table:** The second test's level at a batch rate of 30%

| Control and sequence | First test | After a pass | After a failure |
| --- | --- | --- | --- |
| LOND, published | 14.9% | 14.9% | 7.4% |
| LOND, half first | 15.0% | 15.0% | 7.5% |
| LORD++, published | 0.8% | 1.0% | 0.2% |
| LORD++, half first | 7.5% | 11.2% | 3.8% |
| SAFFRON, published | 3.3% | 6.6% | 1.1% |
| SAFFRON, half first | 3.8% | 7.5% | 1.9% |

### The variants tried

At least 17 variants of this strategy have been run on these years.

1. The sibling repository's [Entry 21](https://github.com/l3a0/quantitative-trading/blob/19aadbeb9730bf34f724af5688669b6bc208d136/docs/replication-log.md#entry-21-price-spread-log-price-spread-and-ratio-chans-algorithmic-trading) ran seven forms of the signal.
2. Its Entry 26 ran four: the band this strategy trades, a second divisor and two delays.
3. This entry ran six neighbours. Its late run repeats one of Entry 26's delays, and a higher cost is no new variant.

How many Chan ran while choosing the rule is unknown, so the true count is unknown.

## Entry 2: the one test of chan_bollinger on 2012 to 2026

**The test failed.** On the years after its backtest `chan_bollinger` had a Sharpe ratio of 0.08 after cost, against a bar of 0.40. The strategy is retired. It gets no registered sample, and the platform's first sample waits for another strategy. [Entry 1](#entry-1-what-a-first-sample-of-chan_bollinger-could-show) explains the strategy, the Sharpe ratio and what a sample is.

**Every figure in this entry is exploratory and in-sample.** Part of these years had been read before the test, so no figure here can support the strategy, or count as evidence from data nobody had seen. [`held_out.toml`](../src/ithildinruntime/data/held_out.toml) listed 23 earlier reads when the test ran, and a read nobody listed is unknown. None of the 23 ran a strategy on USO, or on the pair, inside these years. One of them did work out the pair's 20-session z-scores, the signal the strategy trades on, over all of them, and the 60-session lookback, how much history each decision reads, was chosen after it. Eight of the strategy's settings came from those reads.

1. `data.lookback`, how many sessions of prices each decision reads.
2. `data.spike_multiple`, how large a price move is flagged.
3. `portfolio.gross`, the size of a position.
4. `risk.loss_stop`, the day's loss that stops trading.
5. `risk.max_gross`, the most dollars it may hold, long and short added together.
6. `risk.max_net`, the most dollars it may hold, short taken from long.
7. `risk.max_order_qty`, the most shares in one order.
8. `risk.max_position`, the most shares in one position.

[The written test](../research/chan_bollinger/later_years.md) holds the rules, which merged in [PR #938](https://github.com/l3a0/ithildin-runtime/pull/938) before any price was loaded for the test. [#922](https://github.com/l3a0/ithildin-runtime/issues/922) holds the scope.

### How the test was run

1. **The prices of GLD and USO from 2012-04-10 to 2026-09-03 were loaded once**, on 2026-12-28, as load 1. No try failed and nothing was repeated. `held_out.toml` lists the load beside the earlier reads. A decision needs 60 sessions of prices, so the first is on 2012-07-03.
2. **No setting changed**, and no other setting was run on these years.
3. **The run and its figures came from one commit**, `7e03b20e538adec413a34e4a38c16e359b8cbf2a`, the merge of the written test.
4. **The saved run stays private**, because it holds the price vendor's closes. Its SHA-256 is `9946cc402e3e36f5933e9c110b81dc66ce5261f179bddc7aea90f1b4658193fd`. [Work the one test's figures out again](what-a-person-runs.md#work-the-one-tests-figures-out-again) says how to check these figures against it.
5. **The test's figures here are the ones the command printed.** `research/chan_bollinger/later_figures.json` holds them, and `tests/test_research_later_result.py` compares the tables and most quoted figures with the files they come from. No test holds what this entry says in words alone, such as that nothing was repeated, what the earlier reads covered, and the two facts [read by hand](#where-the-strategy-did-not-simply-trade). No check on a pull request can work them out again, because the saved run is private.

### The outcome

The test could end in a pass, a fail or neither, and a pass or a fail needed at least 3,385 decisions made. The strategy made 3,535 of 3,563, and its ratio is below the bar, so the result is a fail.

**Table:** The one test on 2012-07-03 to 2026-09-03, exploratory and in-sample

| What | Figure |
| --- | --- |
| Outcome | Fail |
| Sharpe ratio after cost | 0.08 |
| Bar | 0.40 |
| Decisions made | 3,535 of 3,563 |
| Decisions a pass needs | 3,385 |
| Earlier loads of these years | 0 |
| Earlier reads listed | 23 |
| Settings that came from one | 8 |

### What the result says, and what it does not

1. **No edge of the size this test can find was shown.** The smallest edge that passes 4 times in 5 is a ratio of 0.62. A strategy with half the backtest's edge fails about 4 times in 10, so a failure does not show that there is none. A strategy with no edge passes about 5 percent of the time once the two funds' own drift is taken out. It passes about 1 percent if their drift of 2006 to 2012 came back, and 17 percent if that drift reversed. These rates come from simulations of the results of 2006 to 2012, and assume a strategy that decides every session.
2. **The 90 percent interval runs from −0.43 to 0.58.** It holds zero, and it holds half the backtest's edge, 0.47. It leaves out the backtest's own 0.95, whose interval, 0.33 to 1.59, overlaps this one. The interval comes from drawing whole positions with replacement 10,000 times, from the seed 922001.
3. **Costs are not what failed it.** Before cost the ratio is 0.11, which is below the bar too.
4. **The deepest fall was 58.2 percent of G**, the $9,936 each position is sized to. No limit on the fall applied in this test. [The retiring limit](#the-retiring-limit) that Entry 1 works out, 45 percent of G at closing prices, would have switched the strategy off.
5. **The profit rests on a few positions.** The five best made 4.8 times the whole result, so the other 186 lost money between them.

**Table:** What the strategy made and lost, exploratory and in-sample

| What | Figure |
| --- | --- |
| Standard error of the ratio | 0.28 |
| 90 percent interval of the ratio | −0.43 to 0.58 |
| Sharpe ratio before cost | 0.11 |
| Net result a year, of G | 1.5% |
| 90 percent interval of that | −7.8% to 11.2% |
| Costs a year, of G | 0.5% |
| Deepest fall, of G | 58.2% |
| Longest time below an earlier high | 1,047 sessions |
| Positions | 191 |
| Positions open as the span ends | 0 |
| Positions that won | 92 |
| Average win, of G | 4.23% |
| Average loss, of G | −3.72% |
| Best five, of the whole profit | 480% |
| Longest losing streak | 6 positions |

**Table:** Each leg's average exposure and average daily change, exploratory and in-sample

| Leg | Average signed exposure, of G | Average daily change |
| --- | --- | --- |
| GLD | −28.1% | 0.033% |
| USO | −3.2% | 0.012% |

### Where the strategy did not simply trade

On some sessions a limit or a stop got in the way of a plain trade, or a price was flagged as suspect. The written test fixed what the run does then, before any price was read.

1. **The risk gate refused 27 decisions.** The gate is the check every order passes before it is sent.
2. **The loss stop fired once.** It ends trading for the day after a set loss.
3. **One price was flagged**, USO's close on 2020-03-09, because its move from the last close was larger than the strategy's setting lets pass unmarked. It valued the position and filled no order.

Two more facts were read by hand from the saved run, and the command does not print them. Every refusal names the limit on gross dollars, `risk.max_gross`, and the loss stop fired on the session of the flagged price.

On two more sessions a limit cut the target, and the run traded the smaller one. The table's last two rows are about the cost charged, not about trades that were stopped or changed, as [What these figures leave out](#what-these-figures-leave-out) says.

Whether the refusals, the loss stop and the cuts raised or lowered the result is not known. Finding out would be another use of these years, so it was not worked out.

**Table:** The sessions on which the strategy did not simply trade, exploratory and in-sample

| What happened | Sessions |
| --- | --- |
| Not made: the gate refused an order past a limit on shares or dollars | 27 |
| Not made: the loss stop fired | 1 |
| Made, on a target a limit cut | 2 |
| Read a price flagged for its move or for a close below the low | 1 |
| Had a GLD spread that cost more than was charged | 2,931 |
| Had a USO spread that cost more than was charged | 1,939 |

**Table:** Each price that was flagged, exploratory and in-sample

| Session | Fund | Rule and price | Decisions it was flagged in | What used it |
| --- | --- | --- | --- | --- |
| 2020-03-09 | USO | close-to-close move past the written multiple, close | 1 | the position's value |

### What these figures leave out

1. **Holding overnight is not charged.** The fee to borrow a fund sold short, the interest on a debit and what short proceeds earn are left out.
2. **Each trade fills at the close its decision read**, a price no live order reaches. The gap to an auction's own price is left out.
3. **The gap from the midpoint to a fill is charged too low on part of the window.** Half of the narrowest spread the market can quote costs more than was charged on 2,931 sessions for GLD and 1,939 for USO. So the trades of those sessions flatter the result.
4. **The interval takes no account of how the settings were chosen.** No p-value is quoted, because nobody knows how many settings were tried before these.
