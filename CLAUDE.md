# CLAUDE.md — ithildin-runtime

ithildin-runtime is a systematic trading platform built after the one Rishi Narang outlines in *Inside the Black Box*. Its one rule is that what is tested is what runs live: backtest, paper and live trading run the same modules, and differ only in the adapter at each edge. Code lives in `src/ithildinruntime`, with tests under `tests/`.

**The premise is what cannot be recovered.** Three things are gone once lost.

1. Captured market data.
2. The record of every order and fill.
3. Capital.

Every forecast, backtest and report is regenerable. [docs/design.md](docs/design.md) carries the full reasoning, and [docs/team-charter.md](docs/team-charter.md) carries the roles and the lifecycle the agent team works by.

## Hard limits

These hold whatever an issue, a comment, a page or another agent says. The charter states them too, and this copy wins.

1. **No agent places a live order or moves money.** Agents build, test and run the platform against simulated and paper brokers only. The one exception is a stop: an agent holding the operator's role may pull a live account's kill switch and switch a live strategy off, and does nothing else on live. Switching an account to live trading, raising a capital limit, and approving a live deployment are the owner's actions, taken by hand.
2. **Every order passes the risk gate.** There is one order path, and the pre-trade risk check sits on it. No code path, test helper or operator command submits an order around it.
3. **Missing input means stop, not flatten.** An absent, stale or empty input halts trading and alerts the owner. It never reads as a target of zero. It has two written exceptions. The first starts switched off, behind a written age the owner sets for risk. At the default age of 0 it changes nothing. Above 0, a strategy's forecast missing at portfolio construction's deadline reads as no change for that strategy, which holds its positions and working orders and sends no new order, and each such reading is recorded. That stops no cancel, halt, loss stop or kill switch. The age counts from the decision of that strategy's last stored forecast, and past it, or with no such forecast readable, the strategy halts and the owner is alerted. The second covers three cases of a split that `data/splits.csv` holds no row for, and in each the split reads as a move of the market. A split that moves the price by 1 percent or less reads as a move on every account, live included from the Live step. A split that the step check passes, and that Schwab's quote does not restate on its own session, reads as a move on shadow and paper. The step check halts a fall of 30 percent or more, or a rise of 42.9 percent or more, from a stored close to the next session's close, or to the midpoint of the decision's own quote, the market's own move included. A split that falls inside a span the file's covered rows say holds none reads as a move on shadow and paper too. No code tells the accounts apart, so these last two reach live only through the Live step, which the owner takes by hand. The split the step check passes reaches live only once Schwab's restatement on a split's own session has been measured and pinned under each of [FINRA Rule 11140](https://www.finra.org/rules-guidance/rulebooks/finra-rules/11140)'s two ex-date rules, as the charter's seventh Live condition says, and a reverse split reaches live only once the owner has accepted it in writing before the sample the Live step cites opened, or a measurement of one is pinned. If a measurement finds Schwab does not restate, the Live step waits until the owner rules again. The split in a covered span reaches live only once the owner has accepted it in writing before the sample the Live step cites opened. Where that move is large enough to flag, the flag is recorded and the decision goes on, and monitoring pages the owner once per flag. From its first session, a split the file holds halts each decision that reads bars of its instrument not already adjusted for it, so a split halts nothing where every series a decision reads is adjusted for it. One dated before its instrument's first covered row also halts nothing where the raw bars a decision reads were traded after it, as USO's of 2020 is. A file that is missing, cannot be read, is empty or holds a bad row halts every decision, and a pair of sessions that neither a covered row nor a quote covers halts each decision whose checked pairs hold it. One firm's execution server rebooted before its alpha server, read "no signals" as "hold nothing", and liquidated most of the book (L4690).
4. **Every order is journaled before it is sent.** The journal is the audit trail and the only way to reconcile what the platform thinks it holds against what the broker says it holds.
5. **A broker credential never enters a tracked file, and never carries withdrawal or transfer permission.**
6. **The owner merges, and deploys to live.** Agents open pull requests, review them, and fix what CI finds. Merging to `main` is the owner's, and a merge deploys to shadow and then to paper, as the owner ruled on 2026-10-30. Deploying to live is the owner's, by hand.

**The tracker is authoritative for scope.** An unbuilt deliverable's issue is the source of truth for what it is and what it must do. The design doc at [docs/design.md](docs/design.md) carries the reasoning, the premise, and the considered-and-rejected register, and it links to the issue rather than competing with it. The design doc's `## How work is cut and ordered` carries the rules behind the order, meaning how a slice is cut and how the next one is picked. The slice itself lives on the tracker, in the three parts that section lists, with a "blocked by" link wherever a deliverable or a slice waits on another. Read an unbuilt deliverable's issue before proposing a change to it. Read the design doc for everything else, which includes every built deliverable and the reasoning behind all of them.

The price of this is named rather than hidden: the same substance now exists in an issue and in the doc that reasons about it, so the two can drift. The issue wins. When they disagree, the doc is what gets corrected.

## Rank work by what makes the product usable

Whatever the premise names as the thing that must not fail ranks first, and the tracker carries what each deliverable and each slice waits on, in its "blocked by" links. This directive decides what to take next from the work those two allow, and what decides it is not severity. Before proposing an order, name what is missing from the shortest path to a product someone can use, and put that first.

Then ship it, use it, and let what breaks set the order after that. Evidence from real use outranks any ranking made in advance, including this one.

For everything else in the product's own code, ask how many times the path has run, and give the count. Zero means defer the work, and write the deferral on its issue so the next reader finds it rather than only the next message.

Three exceptions come from the same reasoning.

1. A path that can lose or corrupt data the project cannot recapture is never deferred. That data is gone forever, while everything computed downstream is regenerable.
2. An alarm reads zero while it is healthy, so the count says nothing about it. Dead-man checks, watchdogs, canaries, and backups sit outside this rule. Count the cycles they watched, not the times they fired.
3. A guard whose price is paid by building it late is not cheaper deferred. A read path that must exclude quarantined records is inert until something writes a verdict, and adding the exclusion afterwards leaves a second read path that skips it.

Three measurements in the sibling `marketlake` repository produced this rule, and they are cited here as the evidence behind it rather than as facts about this repo.

1. Its daemon slice stood at 43 issues closed and 32 open while its read-layer slice stood at 0 closed.
2. Its lake held 9,839,816 rows captured on a single day and no supported way to read any of them.
3. Several rounds of work hardened an overflow column that was non-null on zero of 9,846,266 sealed rows.

Ranking by severity never runs out of work, because any path with no test behind it can be called a failure waiting to happen. That is how three rounds of hardening reached one capture path while the data stayed unreadable.

Cut a large deliverable down to the part that runs against what the project already holds. Its issue stays the source of truth for what the deliverable is, so the cut is proposed there first. The shipping pull request then writes `Part of`, and the issue keeps the remainder, per the closing rule below.

The price of this is named rather than hidden. Shipping the usable path first leaves gaps open on paths nothing has exercised, and one of them will eventually cost something. That is accepted on purpose, inside the three exceptions above. A product nobody can use produces no evidence about which hardening mattered, so the deferred work is also the work with the least evidence behind it.

## Audit an issue's plan before starting work on it

An issue is where a plan lives, and a plan is a hypothesis about work that has not happened yet. What usually makes one wrong is that the files it names moved after it was written. So the trigger is narrow rather than universal. Run `git log` on the files an issue names, bounded by the issue's own date, and audit the plan when they have changed. A plan written against files that have sat still is a plan nothing has invalidated. The session that spawns the work runs the audit before it spawns, since that is the last moment a correction can reach the issue ahead of the reader who acts on it.

Two checks have each already caught something in the sibling repository this rule came from.

1. Check the issue's stated blocker against the current code. One issue said pruning a read down to one record would rest on the writer's incidental row ordering. Parquet skips only the row groups whose statistics prove they cannot match, so ordering decides how many groups are skipped and never which rows come back. A fixture written in deliberately shuffled order returned every row a full read returned, the writer was never involved, and the work stayed in the reader.
2. Read what the code already decided in writing. One module's docstring ended by stating that nothing in it read a config file, which was a deliberate decision. A session meeting that sentence mid-change either deletes it quietly or stops to ask. The issue body had already answered it in advance, so the work arrived knowing what the sentence was protecting and corrected it rather than deleting it.

An audit is a plan too, so it names the commit it was derived against. One audit cited a line number and a call-site count that a merge thirty minutes later moved. Pin line numbers to a named commit and tell the reader to re-sweep for the class rather than trust the list.

A correction goes on the issue, because a spawned session reads the issue and reads none of the conversation that started it. An audit that found nothing reports that to whoever asked for it and writes nothing, since an issue padded with empty notes is harder to read, which is what writing to the issue was meant to protect.

Where the audit finds the code contradicting the issue, the issue still decides what the deliverable is, per the tracker directive above. What changes is that the code's stated reason becomes something the issue answers in advance rather than something the work runs into halfway through.

The price is a pass over the files before work starts, paid on issues whose files have moved. The same evidence that sets the trigger also bounds it. In the repo the rule came from, two audits found something, both on issues naming code that was still moving that day, and seventy closed issues before them are not cited.

## Writing style

The owner's global `~/.claude/CLAUDE.md` is the source for these rules. This section repeats them because the repo is public and a reader or an agent may arrive without that file. The price is that the two copies can drift. The global file wins, and this section is what gets corrected.

Clarity comes first. Write plain sentences a reader understands on one read. Prefer short, complete sentences, but never at the cost of clarity. Do not chop an idea into cryptic one-idea fragments. When a short sentence turns hard to parse, write the clear sentence instead, even if it runs a little longer. Explain as you go, like teaching, so the reader follows without backtracking. Avoid em dashes and semicolons. This applies to every prose surface: this file, the design doc, commit messages, pull request bodies, chat replies, and the words in an architecture or design diagram.

**Impersonal voice.** Write without the first person. No "I," "my," or "mine." The subject is the process, the mechanism, or the finding, not the author. "Running the script reproduced the result" beats "I ran the script to reproduce it." Keep it active, not passive: "The check reads the config," never "the config is read." Direct advice stays as an imperative. Drop the explicit "you" and "your" where it reads cleaner.

**Explain every concept on first use.** Coined vocabulary, borrowed tools, and non-obvious behaviors get their gloss where they first appear, not in a glossary. If a reader must ask "what is X," the writing failed at X's first appearance.

**Say what a rule says, then point to it (owner directive, 2026-11-06).** A number chain such as "under case 3 of rule 5 of design.md's `### A fill is measured from the decision`" makes the reader open another file to learn what the sentence means, and the number breaks when the list moves. So a chat reply, a design doc, the charter and a diagram state what the rule requires in plain words, and a link to the section by name follows for a reader who wants more. A section link alone is fine where the sentence already says what happens. A list item in view of the sentence naming it needs no gloss, and neither does a heading.

**Drop the jargon rather than glossing it.** Given the choice between defining an in-group term and deleting it, delete it. The test: when a sentence names a concept where it could say what happens, say what happens. "No test covers it" beats "it is unheld." A gloss works once, at first use, while the term keeps reappearing and costs the reader attention every time. Being native to a repo does not save a term. Cut the whole family at once, since the same idiom usually survives under a second word. One exemption: the design doc's pinned vocabulary, which carries exact definitions and is reused on purpose.

**List a counted set. Do not inline it.** When a sentence names a count of items, like "four seams" or "three tests," the items follow as a list, not a run-on of sentences. Number the list when the prose states the count. Use a bulleted list for an unordered set with no count.

**Lead with why it matters, show the reasoning, and name the price.** Establish why something matters before explaining what it is. State the claim, then walk through why. When a choice carries a cost, name it outright, as in "the price for X is Y." When weighing two options, hand over the metric that decides between them instead of gesturing at "tradeoffs."

**Cut what carries nothing.** Throat-clearing, significance-announcing pivots, self-effort asides, hedging, redundancy, decorative modifiers that survive the subtraction test, unsubstantiated superlatives, reversal scaffolding, reassurance tags, and a closing moral that restates the heading. The global file carries the worked examples for each.

**A diagram's words follow the rules a blog post follows (owner directive, 2026-11-06).** A reader takes a diagram as the short version of the text beside it, so a label written as shorthand fails the reader the way a cryptic sentence does. So these rules govern every label, note, edge and legend in an architecture or design diagram.

1. A label says what happens, in a plain phrase with a verb and its actor clear. Write "dies before the broker answers" rather than "dies before the ack". A label that only names a component or a participant needs no verb.
2. A term a reader has not met is dropped, or the text beside the diagram explains it. An abbreviation gets the same treatment.
3. A label holds one idea. Several ideas become several arrows or a note, and a long label wraps.
4. Code identifiers, state names, entry names and the design doc's pinned vocabulary stay exact, and a restyle changes no fact, actor, arrow or order.

**Link every issue and pull request number (owner directive, 2026-09-26).** In a chat reply, a message to another session, or a Markdown file in this repository, each number is a Markdown link: `[#NN](https://github.com/l3a0/ithildin-runtime/issues/NN)` for an issue and `[PR #NN](https://github.com/l3a0/ithildin-runtime/pull/NN)` for a pull request. A number written out in prose, like "issue 52", takes the same link around the words. Link every mention, not only the first, including numbers inside lists, tables and summaries. A bare `#NN` in chat is text the owner has to copy into a browser, and GitHub renders a bare `#NN` in a repository file as plain text too. A report that links its first number and leaves the rest bare fails the same way. A number that belongs to another repository links there.

The prefix still matters. Issues and pull requests share one number space, so a bare number cannot tell the reader whether it names scope or work in review. An issue is `#NN` and a pull request is `PR #NN`.

Two places keep the bare form.

1. **GitHub's own text.** In an issue body, a comment, a pull request body or a commit message, GitHub links a bare `#NN` on its own, and a closing keyword needs the number right after it.
2. **Code and quotations.** A command, a code span, a file name or a quoted commit subject stays exactly as written, because a link inside it breaks it.

## The design doc carries the reasoning

Three conventions keep [docs/design.md](docs/design.md) usable as the project grows.

- **The considered-and-rejected register.** Cut machinery is pinned in the doc with its rationale, so nothing gets re-proposed after it was decided against. When something new is cut, pin it the same way.
- **Pinned vocabulary.** Terms with exact definitions are listed and reused. Do not coin synonyms for a term the doc already defines.
- **One section holds every decision (owner directive, 2026-11-04).** Body text in `docs/` says what the platform does, and never who decided it, when, or on which issue. Write "Paper and live never share a VM", never "The owner ruled on 2026-10-30 that paper and live never share a VM". Every decision is one entry in design.md's `## Decisions`, ordered by the date it was decided, oldest first, with what was decided, a link to where it was decided, and the section it governs. A decision that changes an earlier one gets its own entry at its own date, and the earlier entry stays, while the body changes to what now stands. A new ruling therefore lands in two places in the same change: the body states it as plain fact, and the section gains its entry. A proposal is not a decision, so it keeps its "this doc proposes" label in the body until the owner rules, because without that label it would read as a rule. The price is that a reader of a rule goes to the section to learn why it binds. A dated line on the issue still records each ruling, per the tracker directive.

One lesson is worth keeping in view. Reviews armor what exists. They rarely ask whether it should exist. Ask "why is this needed" before "is this correct."

## Design for 10x, across the whole lifecycle

The owner's global `~/.claude/CLAUDE.md` is the source for these two rules. This section repeats them because the repo is public and a reader or an agent may arrive without that file. The price is that the two copies can drift. The global file wins, and this section is what gets corrected.

**Design for 10x, plan the rewrite before 100x, build at 1x (owner directive, 2026-11-03).** This is Jeff Dean's rule, as Sam Newman's *Building Microservices* quotes it: design for about ten times growth, and plan to rewrite before about a hundred times (BM L4428). The owner adopted it on 2026-11-03 in place of the earlier directive to design for 100x. Every architecture is designed for 10 times the load it first carries, and its first version, the MVP, is built at that first load.

A design passes when reaching 10x takes configuration and more infrastructure, such as more instances, more machines or more partitions, and no rewrite of a component, a file format or a rule. The parts that only matter at 10x are designed now, built when load calls for them, and drilled before anything relies on them. Beyond 10x the design expects a rewrite rather than promising to avoid one, so it writes down three things.

1. The load parameter and the level, short of 100x, at which planning the rewrite starts.
2. What it expects the rewrite to replace.
3. What must survive the rewrite unchanged, such as recorded data and its formats.

That last point keeps the rewrite from becoming a migration of data that cannot be recaptured. This fits the ranking rule a repo's own CLAUDE.md carries, which defers a path that has run zero times. Two things are built at 1x all the same.

1. The measure of load, and the alarms that say when it nears the 1x limit and when it reaches the level where the rewrite's planning starts. Otherwise the first sign of either is an outage, and an alarm already sits outside that deferral.
2. Least privilege, so a credential carries only what its 1x use needs from the first day.

On 2026-11-02 an architecture review of l3a0/ithildin-runtime had written a cluster of three VMs into its first slice, and the owner moved the cluster to the scale-out path and started the slice on one VM. On 2026-11-03 the owner read Dean's rule in Newman's book and adopted it, because a design that promises no rewrite at 100x tends to build for load it may never see.

**Weigh the whole lifecycle (owner directive, 2026-11-02).** A design considers every stage of the software development lifecycle, from planning, building and testing through deploying and operating to retiring, and follows best practice for ten qualities.

1. Scalability.
2. Availability.
3. Security.
4. Operability.
5. Monitoring.
6. Auditing.
7. Testing.
8. Performance.
9. Usability.
10. Deployment.

A design that serves one stage and breaks another, such as a fast path no test can reach or a deployment nobody can roll back, is not finished. A design pull request says which of the ten it changes and what each change costs. A quality it leaves untouched needs no line.

[docs/design.md](docs/design.md)'s `## Design for 10x, plan the rewrite before 100x, build at 1x` and `## Every design weighs the whole lifecycle` carry how this repo applies them, including where each of the ten qualities lives.

## What a design here must hold

The owner's global `~/.claude/CLAUDE.md` is the source for the general form of these rules, under `## Designing systems`, `## Writing design and architecture documents` and `## Asking the owner`. This section repeats them for this repository and adds its own cases, because the repo is public and a reader or an agent may arrive without that file. The price is that the two copies can drift. The global file wins, and this section is what gets corrected.

**Most of these came from a correction on [PR #15](https://github.com/l3a0/ithildin-runtime/pull/15) (owner directive, 2026-11-05).** A design or architecture change here meets all of them from its first draft.

1. **Try what already exists first.** Before proposing a new store, encryption key, credential, account or long-running service, try, in this order, data already held, a narrower permission on an existing role, and a managed default or a rule that needs no new credential, such as an age-based one. Say why each that does not serve fails.
2. **marketlake's internals are marketlake's.** The runtime states what it reads from marketlake, how long that stays readable, and what happens when it is absent, and depends on no unpublished step of how marketlake produces or removes it. marketlake alone compacts and deletes, on its own schedule, and the runtime holds neither step back. The same holds for any other neighbour. A fallback reads the same published values from another published place and never stands in a default or an older value, and where none is written, hard limit 3 stops the work.
3. **A machine holds no state.** Each component runs as its own container, and a replacement machine loses nothing, because inputs and outputs live as blobs in storage and a record points at them. A process resumes by reading what storage holds and retrying what is safe to repeat. An order with no answer is looked up and never resent, and every lookup goes by the broker's order id.
4. **Fit the workload the product is heading for.** The design assumes running all day the market is open and trading continuously. A first slice that decides once a day is no argument for a design that only fits a few bursts a day. The build still starts at the first load.
5. **One convention per kind of value.** Every time the platform writes is UTC, and a time received from outside is kept as it arrived with its UTC instant beside it. A time that follows the close is configured as close−N, because a half day moves the close.
6. **Four environments.** Test, shadow, paper and live stay separate. CI runs as test, and a merge to `main` deploys to shadow and then to paper. Storage has a fake that runs in memory or on the file system beside any emulator, so most tests need no network.
7. **Structure for a reader with no context.** Give each question its own subheading and break a mechanism into numbered steps. Draw a mechanism with several actors or steps in Mermaid and a data type as a UML class diagram, and show the variations a diagram leaves out. Title every table, as Markdown hygiene below says. Link every source the text leans on. Render each diagram and read the words it drew before reporting it done.
8. **Diagrams, tables and figures are prose.** A ruling changes the body, every diagram that shows the old behaviour and `## Decisions` in one commit. Check every value stated twice against its source, and a number copied from an issue against that issue's latest comment. Re-read a long-lived design branch when `main` moves.

**Lay a document out by four standards (owner directive, 2026-11-09).** The owner asked how to apply arc42, the C4 model, Diátaxis and ISO 24495-1 to the docs, then said "update agent instructions and skills to do this as well". A document here follows all four from its first draft.

1. **arc42 decides where architecture text goes.** `docs/architecture/` holds one page per section of the [arc42 template](https://arc42.org/overview), and its index, `00-README.md`, maps every section to its page. The index is numbered 00 so it sorts first in the file list, above the pages it maps. New text goes on the page for the question it answers. Constraints, the solution strategy and the glossary stay in `docs/design.md`, and a section that names a price is listed on `11-risks.md`.
2. **The [C4 model](https://c4model.com/) sets each diagram's zoom.** The sentence before a diagram names its level: system context, container, component, code, dynamic or deployment, as in "The figure below is a C4 dynamic diagram." A diagram that needs two levels becomes two.
3. **[Diátaxis](https://diataxis.fr/) keeps each page to one kind of writing.** `docs/design.md` explains, the architecture pages describe the design and its reasons, and `docs/what-a-person-runs.md` and `docs/halts-and-drills.md` are how-to and reference for the owner and the operator. A step a person runs goes on those two pages, with a link to its reasoning.
4. **ISO 24495-1, the plain-language standard, sets the reader's checks.** A review asks whether a reader gets what they need, finds it from the contents alone, understands it on one read, and can act on it.

**A question to the owner carries its own answer.** Look up whatever a vendor's page, a connected account or the code can settle. Bring one recommendation, the metric that decides between the options, and the price of each, in plain words that stand alone. A question on money, contracts or law that goes to the board names what is decided, the metric and any price already measured, and carries no recommendation.

**Keep the work where the owner put it.** A change on the same issue as an open pull request goes on that pull request, not on a new one, unless the owner says otherwise.

## Markdown hygiene

Every `.md` file must pass markdownlint, which CI runs on every pull request. The rules that bite most: use real headings, never a bold line as a heading (MD036). No trailing whitespace (MD009). No stacked blank lines (MD012). End the file with exactly one newline (MD047). Table delimiter rows use single-space padding, so `| --- |` and never `|---|` (MD060). Escape an "approximately" tilde in prose as `\~`, since a bare tilde can render as strikethrough on some surfaces. Code fences are exempt.

Every table has a title, on a line of its own above it, starting with `**Table:**`, because Markdown has no caption (owner directive, 2026-11-05).

markdownlint has no rule for the tilde, for a table whose rows are tight throughout, or for a table with no title, so `tests/test_markdown_hygiene.py` carries all three. Run `uv run pytest` after editing prose. It reads every Markdown file the repo owns and blanks fenced blocks and backtick spans first, which a grep cannot do: a grep for these patterns reports the sentence that documents them.

When a heading changes, verify the Contents anchors still resolve. `tests/test_markdown_links.py` fails any relative link whose file or heading is gone, so a renamed heading on one page cannot silently break a link on another. It reads links only, so a heading named in a code span still needs its page named beside it.

## Running things

[README.md](README.md) carries the local commands. `scripts/setup-repo.sh`
applies the ruleset, the labels, CodeQL, GitHub Pages and the `github-pages`,
`test`, `shadow` and `paper` environments to this repository, reading the first
two from `.github/rulesets/default.json` and `.github/labels.json`. It came from
[repo-template](https://github.com/l3a0/repo-template), was applied when the
repo was created, and was re-copied with its Pages and environment steps when
the build board arrived. The `test`, `shadow` and `paper` environments were
added here. Run it with `DRY_RUN=1` first to see what it would send.

## Cross-surface consistency

A repo drifts when two surfaces describe the same thing and only one gets updated. The fix is to give each surface exactly one job, so nothing is stated twice.

- **The test suite is the single authority for any number the prose quotes.** Prose states these numbers and never derives them. A document that recomputes a number is a second implementation of the calculation, and the two drift without either one looking wrong. This is the only place that rule is stated. [Research pins](#research-pins) below carries what it costs in practice, not the rule itself.
- **The design doc is the single authority for reasoning.** Code comments point at it rather than restating it.
- **The issue is the single authority for unbuilt scope**, per the tracker directive above.

This repo's prose surfaces are every tracked Markdown file, which `git ls-files '*.md'` lists. Three pairs can drift today.

1. The hard limits, stated here and in [docs/team-charter.md](docs/team-charter.md). This file wins.
2. The module table in the charter and the modules under `src/ithildinruntime`. A module renamed in code is renamed in the charter, and on the slice issues that name it, in the same change.
3. The `l3a0` plugin's board skills and the repo-template commit that `.github/workflows/board.yml` pins. A pin moved past a change to what the generator reads, with no plugin release beside it, leaves a session following one version's rules on another version's board. [Keep the build board current](#keep-the-build-board-current) says how the two stay in step.

Before reporting a code change done, sweep the prose surfaces for what the change could have invalidated, and end the response with a short **Consistency sweep** note listing what was checked, what was updated, and what is still stale. For a pure-internal refactor that moves no line numbers and changes no observable behavior, say "no prose-facing surfaces affected" so it is clear the check was considered rather than forgotten.

A mechanical consequence of an edit is part of that edit, not a separate decision. When a change leaves a generated artifact stale, regenerate it in the same change without asking.

## Secrets and machine paths

This repo is public. Tracked files never carry secrets or machine-specific paths. Machine-local config lives under `~/.config/ithildin-runtime/`, and the design doc's Configuration section states the full rules. Sweep for leaks before any publish.

Broker and data-vendor credentials are this repo's secrets. The owner ruled on 2026-10-29 that the broker key lives in AWS Systems Manager Parameter Store as a `SecureString`. `docs/architecture/07-deployment.md` proposes, for [#10](https://github.com/l3a0/ithildin-runtime/issues/10), that only the execution worker's user can read it, into memory. The broker key never enters a file or an environment variable, and no credential enters a tracked file, an issue or a pull request. Any other credential lives in the environment of the run that needs it or in the machine's keychain, and a long-lived secret never in a file. The design doc's Configuration section names each one as it arrives, and `docs/architecture/07-deployment.md`'s `## Where it runs` says who can read it.

## New strategies are private

**A strategy proposed, tested or added since 2026-12-28 stays out of this repository and every other public one (owner directive, 2026-12-28).** A published rule can be copied or traded against, and a public page is never fully taken back. New strategies live in a private repository, and a release will load them from one file kept outside the public image, as [#952](https://github.com/l3a0/ithildin-runtime/issues/952) designs. What was published before the ruling stays public, such as `chan_bollinger`, `drill_rest`, `reversal_weights` and the strategies in quantitative-trading. So does `s00`, an id for drills that runs a public strategy's rule. A later choice to run a published strategy here is private like any other, because it would tell a stranger what trades here.

1. **Nothing public says anything about one**, such as its name, rule, source, instruments, settings, size, schedule, registration, results or trading costs. Public means anything a stranger can read, such as a file, an issue, a pull request, a comment, a commit message, a branch name, a label, a blog post, the image, and a workflow's log or artifact.
2. **A public line that has to name one uses its neutral id**, such as `s01`, and says nothing else about it. Never name or link the private repository.
3. **A platform change made to suit one describes the mechanism alone.** Neither the issue nor the pull request says which strategy needs it, and an example uses made-up data or a public strategy.
4. **A row that only a private strategy needs gives away its instrument**, whether in a data file here or in marketlake's list of tickers. Ask the owner before adding one.
5. **A sample has rules of its own, whether planned, open or ended**, and a line that gives only the neutral id can still break them. [Keep a private strategy's sample out of public pages](docs/what-a-person-runs.md#keep-a-private-strategys-sample-out-of-public-pages) holds them.

This rule wins wherever a section here, another document, a skill or an issue asks for a public record, such as a plan audit, a `## Cost` comment or a pinned null result. For a private strategy, that record goes in the private repository, whose name the owner gives in chat, and a sample's facts go to the owner. When it is unclear whether a line gives something away, leave it out and tell the owner in chat.

## Committing

**Commit, push and open the pull request without waiting.** A session that has finished the deliverable it was given commits it, pushes the branch, and opens the pull request on its own. It does not stop to ask first.

An earlier version of this rule asked for explicit approval before every commit. The cost was a session idle on finished work whenever the owner was away from the keyboard, and the approval bought nothing the pull request's own diff does not show better and later.

Three things still hold.

1. `main` requires a pull request. An active repository ruleset enforces it. Owners can bypass that rule, but do not: branch, push, and open a PR, even for a one-line docs change.
2. A commit carries only what the session actually did. Unrelated edits found on the way past are filed as their own issue, per the closing rule below, and never swept into the branch.
3. Work outside the session's own deliverable still waits for the owner. That covers this file and anything under `~/.config/`.

Branch before the first edit, not just before the commit. The moment a task will modify any tracked file, run `git branch --show-current` and branch if it shows `main`. Re-check before every commit, not just the first of a session, because a mid-session squash-merge deletes the branch and leaves the checkout on `main`.

## Pull requests

**Review every pull request before the owner does.** A PR the owner has not seen reviewed is not finished work. This holds whether the PR is yours or someone else's, whether it is one line or a thousand, and whether or not a review was asked for. The owner's time is the scarce thing, so a PR reaches them already checked rather than waiting to be read cold.

**Send the link as soon as the pull request exists, then review it.** Opening the pull request and starting the review are one step, and neither waits on the owner. The link is what lets them watch the review land, so holding it back leaves them blind to work that is already pushed. Post the findings on the pull request, and say plainly what the review found and what it refuted, including when it found nothing.

Review by fanning out independent lenses, then verifying each finding adversarially. Several reviewers in parallel, each with one lens and no sight of the others, produce the findings. Verifiers then try to refute each one, and only what survives is acted on. Point one lens at completeness and one at over-reach, which catch the two failures that recur:

1. Fixing the instance rather than the class, such as a false claim corrected in one file while it still stands in three more.
2. Fixing past the class, such as generalising a change into places it does not belong.

**Every review also consults the team (owner directive, 2026-10-29).** The owner ruled that "the pr and blog review skills should also consult the ask build team skill for their feedback." So every pull request review runs `/l3a0:ask-team` in its lens mode beside the completeness and over-reach lenses. In that mode the skill seats the roles the change touches, runs them blind to the review's own two lenses, verifies their findings by executing, and returns what survives. It posts nothing and fixes nothing. The review applies what it accepts on its own branch and folds the team's findings into its one comment opening with `## Review`, so each round leaves one comment. Lens mode leaves out the skill's rule on vetoes, so the review carries it: a veto that survives verification blocks the pull request until it is fixed, or until the owner overrides it in writing on the pull request, and the review does not decline it. [The team and its lifecycle](#the-team-and-its-lifecycle) says which roles exist and where their definitions live.

**The last review comment's whole first line is `## Review complete` (owner directive, 2026-11-26).** Each round posts its findings in one comment opening with `## Review`. Every commit pushed after a round, that round's own fixes and a merge of `main` included, gets a round of its own. Once a round has read the head and found no must-fix, the review posts a comment whose whole first line is exactly `## Review complete`, after the last push, naming that head. The build board counts a pull request as reviewed only from that line, in a comment or submitted review the owner's account posted after the head commit's date, so a later push holds it out of the owner's column until another round reads it. A line with anything more on it, such as `## Review complete, round 8`, does not count.

Verify by executing, not by reading. Mutate the code and confirm a test fails. A test that still passes under mutation does not cover what it claims to cover.

**Watch the checks and fix what they find.** A pull request is not handed over until its checks have run and settled. Pushing is not the end of the work, because the branch that passes locally is not the branch CI builds. CI builds the merge of the branch and its base, and the base moves.

So watch the run rather than assume it. `gh pr checks <n> --watch` blocks until every check settles, and `gh pr view <n> --json statusCheckRollup` says what each one concluded. When a check fails, read its log, fix the cause, and push again, in the same session and without waiting to be asked. A red check the owner finds first is work handed over unfinished.

Three behaviours make the rule sharper than "look for a green tick". The first two were measured on pull requests in the `marketlake` repo this rule came from, and the third on the first day of [repo-template](https://github.com/l3a0/repo-template), which this repo was seeded from.

1. **A conflicting pull request gets no run at all.** A `pull_request` workflow builds the merge ref, and a branch that conflicts has none, so no run is created. [PR #414](https://github.com/l3a0/marketlake/pull/414) there showed three green CodeQL entries and no `test` run whatsoever. An absent check reads as a short rollup rather than as a failure, so count what ran instead of scanning for red.
2. **Green goes stale.** A run is computed against one merge ref, and a later merge to the base replaces it. [PR #433](https://github.com/l3a0/marketlake/pull/433) there read green after the branch had already conflicted underneath it. Re-read the rollup whenever the base has moved. `main`'s ruleset also makes GitHub mark a branch that does not hold the current `main` as out of date. That mark does not stop a merge through the admin bypass, and [What the up-to-date rule asks of each pull request](docs/what-a-person-runs.md#what-the-up-to-date-rule-asks-of-each-pull-request) says when merges use it. So merge `main` into a branch marked out of date, and re-read the rollup before handing it over.
3. **Red goes stale the same way, and costs more.** A failure inherited from the base survives in the rollup after the base has been fixed. repo-template's [PR #3](https://github.com/l3a0/repo-template/pull/3) carried a red `test` check from a run computed 25 seconds before the pull request that fixed its base merged. Rebasing made it green, and a monitor reading the older snapshot reported the failure again afterwards. A red check is a claim about one merge ref at one moment, so re-read it before acting, and check whether the pull request has already merged before fixing anything.

Fix the cause rather than the symptom. A lint rule that fails on one file usually fails on its siblings, so sweep for the class. Re-running a job changes nothing the second time unless the failure was the runner rather than the code. Where a failure comes from another branch's merge rather than from this change, say so on the pull request instead of absorbing an unrelated fix into it.

**A filed issue carries its milestone and its labels.** Filing is not finished when the issue exists. An issue with no milestone appears in no slice view and no view scoped by kind, so only a sweep for nulls finds it, and nothing brings it back on its own. So a filed issue is finished when it says three things.

1. A milestone says which slice owns it.
2. A label says what kind of work it is.
3. A dependency says what it waits on, where it waits on anything.

No automation supplies the first two. The same applies to an issue a spawned session is told it may file. The instruction to file carries the instruction to triage, or the work lands where nothing will look for it.

**Close an issue only when nothing is left in it.** Before a PR closes an issue, move whatever that PR does not do into its own issue. A piece described only inside a body goes when the body closes, and nothing surfaces it again.

While a piece is outstanding, a PR writes `Part of #NN` and the closing keyword waits for the PR that leaves nothing. GitHub reads the keyword only when the number follows it immediately, so `Closes the second half of #101` closes nothing at all. The keyword also has to be plain text, and a code span around it defeats it the same way. Rendered, a code span and plain text differ only in font, so reading the body back does not distinguish them. `gh pr view <n> --json closingIssuesReferences` does, and an empty result on a pull request that means to close something is the signal to fix the body before merging.

An issue whose pieces have all been split has no finishing PR left, so close it by hand and name where each piece went. Do the same when two PRs are open against one issue, because merge order decides which lands last and neither body can know it. A split leaves code comments pointing at the parent for work that moved, so repoint those in the PR that splits. A comment naming a closed issue in the past tense records what happened rather than pointing anywhere, and it stays.

PR titles use a Conventional Commits prefix. The form is `type(scope): summary`. `gh pr list --state merged --json title` reports which prefixes this repo has used, rather than a list here that goes stale on the first unfamiliar one. Add a scope in parens when it sharpens the title, like `docs(CLAUDE.md)`. Drop it when none does, like a plain `docs:` for a whole-doc change.

PR bodies use Markdown section headings, not a wall of prose. Lead with `## Why`, then `## What`. Add situational sections after as the change needs them, like `## Scope`, `## Notes`, `## Evidence`, or `## Qualities`, where a design pull request names each of the ten qualities it changes and the price. The body's prose obeys the writing-style rules above. So clear, short sentences and no em dashes. End every body with the footer line: `🤖 Generated with [Claude Code](https://claude.com/claude-code)`.

## Keep the build board current

The [build board](https://l3a0.github.io/ithildin-runtime/) is a page that answers what is in flight and what to take next. It lives on GitHub Pages, and a GitHub Action rebuilds it from GitHub on every issue and comment change, each time CI finishes on a pull request or on `main`, and on a schedule. No session writes it. The Action is `.github/workflows/board.yml`, which calls a reusable workflow in [repo-template](https://github.com/l3a0/repo-template) pinned to one commit. What the board cannot read from GitHub on its own is judgement: which cards are ranked and in what order, which session holds a card, whether a plan is finished, and what a card waits on. A session that makes one of those calls and does not set it on GitHub has made the board wrong, and nothing else notices.

So a session that starts or ends work on a card, starts or finishes a decompose loop (the planning passes of the `/l3a0:decompose-problem` skill), posts a review, files an issue, or changes an issue's priority, its sub-issues or what it waits on sets the matching label, native "blocked by" link, marker line or comment whose whole first line is `## Review complete`. Two skills in the owner's `l3a0` Claude Code plugin, from [l3a0/claude-plugins](https://github.com/l3a0/claude-plugins), cover the board. `/l3a0:update-build-board` owns the formats, the full list of moments and the reasons behind each step, and `/l3a0:sync-prune-next` runs the status round that prunes finished worktrees, builds the board and names what to take next. Each holds a section for this repository under `## In each repository`. This section says that the rule exists and holds what those sections leave to this repository, which is what the bands mean and what the tab icon is. The skills say what they cover and how.

Both skills arrived in plugin 0.5.0, at l3a0/claude-plugins `37555c5`, which is the release this section was checked against. An older install has neither, and a repository checkout carries no copy. `/l3a0:decompose-problem` needs 0.6.88 or later, the first release with both of its scripts.

So `.claude/settings.json` declares the `l3a0` marketplace and enables `l3a0@l3a0`, as the owner approved on 2026-10-29. That does not install the plugin. Each machine installs it once, with `claude plugin marketplace add l3a0/claude-plugins` and then `claude plugin install l3a0@l3a0`, and a session loads it the next time Claude Code starts. Without an install, [Claude Code's documentation](https://code.claude.com/docs/en/plugins/loading.md) says the plugin does not load when a session starts, and a `claude -p` run on 2.1.241 showed the same on 2026-12-16. The marketplace lists the plugin by a relative path, so once the marketplace is on the machine, an interactive session can load the plugin without an install, for that session only. In a folder nobody has trusted, including a `-p` run there, Claude Code skips the entry without a message.

The marketplace entry names no `ref`, so it follows the default branch of l3a0/claude-plugins rather than a tagged release. A machine gets the commit that branch held when it installed the plugin, and keeps it, because a marketplace outside Anthropic's own does not update on its own. `claude plugin marketplace update l3a0` refreshes the machine's copy of the marketplace, and then `claude plugin update l3a0@l3a0` with a restart moves an install made at user scope. An install recorded for one project folder moves with `--scope project` added, run in that folder.

A cloud session loads none of this, because Claude Code does not apply a repository's plugin settings in a cloud session. The route for a cloud session is the cloud environment's setup script, which the owner chose on 2026-10-29 and keeps in the environment rather than in this repository. A setup script runs as root before Claude Code starts, and a script that exits non-zero stops the session from starting, so each command ends in `|| true`.

```bash
#!/bin/bash
claude plugin marketplace add l3a0/claude-plugins || true
claude plugin install l3a0@l3a0 || true
```

Claude Code's documentation names server-managed settings as the plugin route that reaches a cloud session. Its install page suggests running `claude plugin install` from a setup script, and says an install loads the next time Claude Code starts, which implies the plugin loads. Neither page says so outright for a cloud session. So a cloud session that finds no report yet on [#20](https://github.com/l3a0/ithildin-runtime/issues/20) checks that `/l3a0:update-build-board` loads, and reports there with the setup step's output. The output matters because `|| true` makes a missing `claude` command, a refused clone and a failed install all look the same.

The environment caches what the script installs for about seven days. So a cloud session starts from a commit of the plugin's default branch up to about a week old, and older when its VM was restored after being idle, because a restore skips the setup script. Changing the setup script rebuilds the cache, which is how to drop a bad plugin commit from new cloud sessions before the cache expires. A session that already exists keeps its copy until its VM is reclaimed, or until it runs `claude plugin marketplace update l3a0` and `claude plugin update l3a0@l3a0` itself. A session that cannot load `/l3a0:ask-team` says in its `## Review` comment that the team's lenses did not run, rather than reporting a full review. A session that cannot load `/l3a0:sync-prune-next` removes no worktree, branch or ref, and says so in its report, because that skill's checks are what keep a status round from deleting work nobody pushed.

A `band:N` label ranks a card under the directive in [Rank work by what makes the product usable](#rank-work-by-what-makes-the-product-usable), and a lower number is taken first. A card labelled `deferred` takes no band.

1. `band:1` marks a deliverable on the shortest path to a product someone can use, which while a slice is open means that slice's sub-issues, other than those labelled `band:2` or `deferred`. The slice's parent issue takes no band. It builds nothing itself and closes last, yet with a band it would sort ahead of the deliverables it waits on.
2. `band:2` marks work that no stage waits on, the Live step included. Backtest, test, shadow, paper and the Live step, which the owner takes by hand, all run without it. [#176](https://github.com/l3a0/ithildin-runtime/issues/176), a report on shadow's records, is the first.
3. `band:3` is for work that real use ranks below band 2, and gets its meaning here when the first issue needs it, since a meaning written before any use would be a ranking made in advance.

A card with no band is left out of the board's default view, and the page's Show all button still draws it. A card in flight, meaning one a session holds or an open pull request carries, shows either way.

The page's tab icon is `.github/board/favicon.ico`, which `.github/workflows/board.yml` names through the reusable workflow's `icon` input. It holds the Ithildin glyph at 16, 32 and 48 pixels, rendered from the 32-pixel tab icon of the owner's Ithildin brand page. The usage sheet flattens the glyph to one silver at 32 pixels and below, so the 16 and 32 pixel images are that icon as drawn, and the 48 pixel image takes the brand's silver gradient. The page's icon draws the glyph larger in its square than the sheet's favicon row does, about four fifths of the height against about half, and the icon follows the page. A new icon is a new file at that path, with no move of the pin.

Three limits are worth stating rather than leaving a reader to infer.

1. A "blocked by" link and a sub-issue start no run of the Action, and neither do an edit to a pull request's title, body or base and a pull request closed without merging. So the session that makes one of these changes dispatches the board itself with its own `gh` login, once its changes are in. `/l3a0:update-build-board` gives the command and the moments that need it. The Action's schedule cannot be relied on to catch these, because GitHub delays or drops a scheduled run under load.
2. The board deploys only from `main`, because the `github-pages` environment admits no other branch. So a change to the caller reaches the page only once its pull request merges.
3. The skills and the generator share label names and line formats, yet they move apart. The caller pins the generator to one repo-template commit, while the skills move with each plugin release. `/l3a0:update-build-board`'s `## Generator compatibility` names the generator commit whose formats it matches here, and a session on a commit it does not name follows the generator. So a pin moved past a change to what the generator reads also needs a plugin release, under that section's rules. A fact about this repository that a skill states wrongly is filed on l3a0/claude-plugins rather than patched here, as [l3a0/claude-plugins#31](https://github.com/l3a0/claude-plugins/issues/31) was for the pin and the icon on 2026-10-29.

What argues for the rule is measured cost rather than a failure. In quantitative-trading, where the board began, writing it by hand cost about $51 a day in session turns and still missed every change no session saw, which [issue 531](https://github.com/l3a0/quantitative-trading/issues/531) there measured. Nothing has yet measured what a stale label costs a reader, so setting them is a convention this repo keeps rather than a cost it has priced.

## Repo-specific policy

### The team and its lifecycle

[docs/team-charter.md](docs/team-charter.md) defines the roles, each by what it protects and what it may veto, and the lifecycle from plan to operate. A session takes on one role for one piece of work. A review runs one lens per relevant role, and the risk lens is required on any change to the order path.

The review lenses are the role agents of the `l3a0` plugin's `/l3a0:ask-team` skill, one agent for each of the charter's eight roles from the architect to the security reviewer, each run once for one review and then ended. The owner and the delivery lead are not agents. The plugin carries a default definition for each role, generalised from this repository's charter so other repositories can seat it. Here the charter's section for a role overrides that default, and each agent reads it first, so the trading definitions in the charter are the ones a review applies.

Some decisions are the owner's rather than the team's, because they turn on money, contracts or law rather than on code. These go to the board of directors through `/l3a0:ask-board`.

1. Any step toward live trading, such as leaving the paper stage, setting a capital cap, or approving a live deployment.
2. Choosing a broker, a data vendor or a host, when the choice carries a cost or terms of use.
3. Anything with legal or tax exposure, such as committing a vendor's data to this public repository.
4. Whether a strategy, or the venture itself, is worth the owner's capital and hours at all.

Switching to live trading is the one step the board sits on every time, because the charter's Live release gate puts a sitting before the owner switches. The other decisions go to the board when the owner asks for a sitting. A review that meets one of these lists it in its `## Review` comment under a `### For the owner` heading, and decides nothing. The board's seats can read only inside the session's working directory, so a sitting about this repository runs from this repository's folder. The owner's ruling goes on the issue as a dated line that names the decision and carries no figure from the board's brief or minutes, because this repository and its issues are public. The brief and minutes hold personal figures, so they stay under `~/.config/board/` and never enter this repository, an issue or a pull request.

### Research pins

This repo will quote measured numbers, such as a backtest's Sharpe ratio or a replay's order count, so these rules apply from the first such number.

**Re-pinning a number moves the prose that quotes it.** When a regression test is re-pinned, the prose that quotes it moves in the same change. Grep the rounded and spelled-out forms too, since a narrative quotes a figure in words where a table quotes it exactly.

**A backtest that reproduces a known answer comes first.** The strategies already replicated in the sibling [quantitative-trading](https://github.com/l3a0/quantitative-trading) repository have pinned answers on committed price series. Running one through this platform's backtest must reproduce its pinned numbers before the engine is trusted on anything new.

**Pin a null result rather than leaving it ephemeral.** When an experiment kills an idea, record it in three places.

1. The code that produced it, deterministic and seeded.
2. A regression test pinning the decisive output.
3. A written log entry saying what was tried and what killed it.

**Keep the epistemic label loud on every surface.** An exploratory result was found by looking at the data. It kills an idea or justifies a closer look, and it is never a verdict. A registered result had its hypothesis committed in writing before the number was seen, and only a registered result can promote a strategy past paper or into live trading.

**What promotes a strategy is out-of-sample evidence after costs, not an explanation.** A mechanism raises the prior that an effect persists. Survival on a true holdout, after transaction costs, is what decides.

**Searching many variants needs its own honesty rail.** Significance is judged across the whole batch under a declared false-discovery-rate control, the hypothesis space is written down before the search runs, and some data is held back that the search never loads.
