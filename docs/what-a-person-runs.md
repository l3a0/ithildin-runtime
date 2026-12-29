# What a person runs

This page is for the owner and the operator. It is reference and how-to: the one command line tool, its commands, how a person goes from an alarm to the command that answers it, the steps the owner takes once per account, the command that measures a stress move, the one that counts how often recorded quotes would be refused, and the one that works out a strategy's gap terms from them. The reasoning behind each rule sits in [the architecture](architecture/00-README.md) and [design.md](design.md), and each drill's steps sit in [halts-and-drills.md](halts-and-drills.md).

## Contents

- [What a person runs](#what-a-person-runs)
  - [One command line tool, run off the VM](#one-command-line-tool-run-off-the-vm)
  - [The commands](#the-commands)
  - [From an alarm to a command](#from-an-alarm-to-a-command)
  - [Steps the owner takes once per account](#steps-the-owner-takes-once-per-account)
  - [Measure a stress move](#measure-a-stress-move)
  - [Write a row of the record of splits](#write-a-row-of-the-record-of-splits)
  - [Hold out a window, and load one](#hold-out-a-window-and-load-one)
  - [Count how often quotes would be refused](#count-how-often-quotes-would-be-refused)
  - [Work out a strategy's gap terms](#work-out-a-strategys-gap-terms)
  - [Measure the capture lag](#measure-the-capture-lag)
  - [Store the sealed rows of a session](#store-the-sealed-rows-of-a-session)
  - [The processes a VM runs](#the-processes-a-vm-runs)
  - [Set up the test environment](#set-up-the-test-environment)
  - [Set up the shadow environment](#set-up-the-shadow-environment)
  - [Set up the paper environment](#set-up-the-paper-environment)
  - [Check an apply on shadow and paper](#check-an-apply-on-shadow-and-paper)
  - [Guard each runtime account from the management account](#guard-each-runtime-account-from-the-management-account)
  - [Work on shadow's VM](#work-on-shadows-vm)
  - [Drill shadow before paper's gate](#drill-shadow-before-papers-gate)
  - [Turn shadow's evening step off and on](#turn-shadows-evening-step-off-and-on)
  - [Drill shadow's evening step](#drill-shadows-evening-step)
  - [Turn paper's overnight replay off and on](#turn-papers-overnight-replay-off-and-on)
  - [Drill paper's overnight replay](#drill-papers-overnight-replay)
  - [Drill a release that fails a Startup check on paper](#drill-a-release-that-fails-a-startup-check-on-paper)
  - [Drill a restart switch on paper](#drill-a-restart-switch-on-paper)
  - [Drill the log shipper's alarms on paper](#drill-the-log-shippers-alarms-on-paper)
  - [Send paper's first order](#send-papers-first-order)
  - [Open a registered sample on paper](#open-a-registered-sample-on-paper)
  - [Read the broker's clock offsets on paper](#read-the-brokers-clock-offsets-on-paper)
  - [Publish the runtime's image](#publish-the-runtimes-image)
  - [Deploy each merge to shadow](#deploy-each-merge-to-shadow)
  - [Apply main's ruleset after it changes](#apply-mains-ruleset-after-it-changes)
  - [Check GitHub's settings against the repository](#check-githubs-settings-against-the-repository)

## What a person runs

The platform halts rather than guess, so every halt that needs judgement
waits for a person, and the person's actions are as much a part of the
record as the platform's. The owner or
the operator clears a halt, and only the owner clears a live account's
kill switch, apart from the pull a live drill the owner approved makes and clears. This
section is this doc's proposal for what those commands are and how an alarm
leads to one, for [#11](https://github.com/l3a0/ithildin-runtime/issues/11).

### One command line tool, run off the VM

#### Where the tool runs

A person acts through one command line tool, `ithildin`. It runs from the owner's or the operator's own machine with their own AWS credential, never on the runtime's VM. It reads and writes S3 only, so it needs nothing from the VM and works while the VM is down.

#### How a person's write is checked

Its writes go through the same journal, in the `journal` package, and the same storage contract, in `core`, that the workers use. So a person's entry is checked, chained and refused on a stale number exactly as a worker's is. The tool fetches the journal's end before it journals, since every step fetches and syncs before changing state. The two stops' blobs are written before that, each by a write that settles its own race through the store's condition, as design.md's `## Processes and files` says.

#### How a false name in an entry is caught

The tool writes the identity AWS reports for the caller into each entry a person's command journals, `clear`, `stop_cleared`, `switch_pull_named`, `switch_clear_named`, `strategy_off` and `strategy_on`, but S3 does not stop a caller writing any name it likes. This doc proposes two things to cover that, for [#11](https://github.com/l3a0/ithildin-runtime/issues/11), and neither is built yet.

1. CloudTrail records every write to these places, in a bucket only the owner can change:

   - the journal
   - the switch
   - `stop.json`
   - each strategy's `off.json`
   - the leases
   - the overrides
   - `accounts/<account>/releases/`
   - the halt folders
   - the hard caps
   - the owner's records
   - `release/`

2. Monitoring alarms when an entry's named identity differs from the one CloudTrail recorded.

Every principal but the owner would refuse `cloudtrail:StopLogging`, `DeleteTrail`, `UpdateTrail` and `PutEventSelectors`, and [the drill on CloudTrail](halts-and-drills.md#drills-with-no-alarm) would try each.

#### Which credentials the tool uses

Two credentials hold what the VM's credential deliberately cannot.

1. **The owner's**, which may do everything below on any account.
2. **The operator's**, which acts on paper and shadow accounts only, plus pulling a live account's switch and switching a live strategy off, since each can only stop trading. It cannot clear a live account's halt, switch or lease, or write a live account's override.

Only the owner resumes live trading. The charter makes the operator an agent role, and hard limit 1 keeps agents to simulated and paper brokers, apart from its one exception, a live pull and a live switch-off.

#### The owner's credential

The owner's credential is a role reached through IAM Identity Center or an MFA sign-in behind a hardware key, with sessions of an hour at most.

A hardware key guards the sign-in, not what the sign-in leaves behind. Three facts about an IAM Identity Center session show what it leaves.

1. It [lasts eight hours by default](https://docs.aws.amazon.com/singlesignon/latest/userguide/user-interactive-sessions.html).
2. Its token sits in `~/.aws/sso/cache`, where any process of that user can read it.
3. While it lasts, it mints credentials for every permission set the user holds.

Agent sessions run as the owner's user on the owner's machine, so the owner's live-writing permission set is never signed in where agents run. It lives under a separate OS user or device, with a session short enough to need a fresh key touch. Before live is switched on, the owner tries a write to the owner's records with everything an agent session can reach, while the owner's login is still valid, and sees it refused, as the Live row of [the charter's stages](team-charter.md#5-release) says.

Agent sessions use the owner's AWS login on test, shadow and paper, with the owner's permission. So AWS refuses a session there only what it refuses the owner's role, and the written rules alone limit the rest. The rest includes routes to paper's broker key, as [What guards the key inside each environment's account](architecture/07-deployment.md#what-guards-the-key-inside-each-environments-account) says.

#### The operator's credential

The operator's is a short-lived principal of its own. The operator is an agent role, so its credential cannot rest on a hardware key. It has no owner permission set, sessions of an hour or less and no path to the owner's cache. How an agent session receives it is a runbook item on [#11](https://github.com/l3a0/ithildin-runtime/issues/11).

#### Both credentials and each bucket's policy

Neither holds a long-lived secret in a file. Each environment's bucket policy names each role, and these rules hold.

- The live bucket's policy enforces the owner's split.
- Inside every bucket, overrides sit under a prefix of their own per account, apart from the journal.
- Only the owner's role may write a live account's overrides, and no runtime role may write any override.
- Journal entries are created, never replaced, by execution, monitoring and the supervisor, by the `ithildin` tool for the person running it, and on live by the VM change credential for the kill switch pull it makes before rolling a VM image back, and by the approved drill role for its own drill's pull and clear.
- On the live bucket, the switch, lease, override and release keys refuse every person's principal but the owner's, the operator's pull and strategy off switch aside.
- The runtime's own roles keep the grants [The runtime's credential does only what the rules need](architecture/07-deployment.md#rule-5-the-runtimes-credential-does-only-what-the-rules-need) gives them there.

#### Which duty each credential holds

A larger team would split these duties among several people. Here one person and one agent hold them, so every duty sits with the owner's credential, the operator's, or either one. A cell that names both means either may act alone.

Two credentials keep duties apart only if a different principal holds each. So a duty gets a credential of its own when a different principal takes it on, such as a second person on call or a read-only auditor.

[The commands](#the-commands) says what each clear, override and pin command does. The hard caps are the risk gate's fixed limits.

**Table:** Which credential holds each duty on each kind of account

| Duty | Shadow and paper | Live |
| --- | --- | --- |
| Release a build | The owner's merge deploys it | The owner, by hand |
| Change the infrastructure | Follows the owner's merge at once, with one exception. The owner applies a bootstrap, which holds the roles, or a bucket by hand | The owner, behind live's reviewer |
| Roll back by the release's pin | The owner or the operator | The owner |
| Remove a block record with `ithildin pin unblock` | The owner | The owner |
| Pull the kill switch | The owner or the operator | The owner or the operator. A rollback of a VM image on live also pulls it by itself |
| Switch a strategy off | Any person's credential | Any person's credential |
| Switch a strategy back on | The owner or the operator | The owner |
| Clear a halt, a fired loss stop or the kill switch | The owner or the operator | The owner. A live drill the owner approved also clears the kill switch it pulled itself |
| Clear an account's lease | The owner or the operator | The owner |
| Write an override | The owner or the operator | The owner |
| Change the hard caps | The owner | The owner |
| Open a registered sample the owner merged, or withdraw an opening that never reached the journal | The owner or the operator, on paper alone | Nobody |
| Return a tightened limit to its value at the sample's opening | Not decided | The owner |
| Use the switch that stops restarts and scaling | The operator | The owner |
| Confirm a fill the platform did not send, as the broker's own trade or another's | The owner | The owner |
| Read the log and state stores | The owner or the operator | The owner or the operator |
| Write a page's sent record by hand, to free a claim monitoring cannot read, as [What each reason of a withheld ping asks](halts-and-drills.md#what-each-reason-of-a-withheld-ping-asks) says | The owner | The owner |
| Restart monitoring's unit, such as on the page saying monitoring's watch has gone silent, except while a withheld ping's line says `its time could not be kept across a restart`, which the next row covers. Both of monitoring's state files outlive the restart, and monitoring holds owed at start every claim of its run, every flag claim and every claim under `load/`, with no sent record, so the restart hides no page whose claim the store took | The owner or the operator | The owner |
| Delete a `refused.json`, or restart monitoring's unit while a withheld ping's line says `its time could not be kept across a restart`, under the rule in [What each reason of a withheld ping asks](halts-and-drills.md#what-each-reason-of-a-withheld-ping-asks). That rule's third step, rebooting or replacing the VM, waits on who ends a VM, which [#11](https://github.com/l3a0/ithildin-runtime/issues/11) has still to say | The owner | The owner |

The operator approves no apply to any environment.

### The commands

#### How to run the tool

The tool runs on a laptop from a checkout of this repository, under the person's own AWS login, and never on the VM.

1. Sign in to AWS with `aws login --profile ithildin-owner`, and to GitHub with `gh auth login`. The four commands that read need only the AWS login.

   The tool reaches each account through the AWS profile named for its environment, `ithildin-<environment>`, so `shadow1` through `ithildin-shadow` and `paper1` through `ithildin-paper`. Each assumes its account's role from `ithildin-owner`, and step 2 of [Reach the shadow account](#reach-the-shadow-account) and of [Reach the paper account](#reach-the-paper-account) adds it. The tool assumes that role afresh, under a session policy that allows only reading, writing, deleting and listing the account's own bucket, `ithildin-runtime-<environment>`, and denies every `ssm:`, `kms:` and `sts:` action, so a fault in the tool cannot read the broker key, write a parameter or reach IAM. `ithildin restart off` and `ithildin restart on` are the exception. They assume the role under a policy that allows only reading and writing the environment's restart switches, under `/ithildin/<environment>/restart/`, and denies every other action and every other parameter. `ithildin dashboard` assumes the role under a narrower policy, which allows only getting and listing the bucket and denies every other action outright, because the page stays open for hours. It also refuses getting the account and settings pages that execution's recover and close stages store under each run, and the send stage's reads of the broker, since the dashboard reads none of them. The settings pages hold the account's whitelist of withdrawal addresses. `RefuseTheBrokersPages`, in the bootstrap module's `roles.tf`, lists these keys. An explicit deny wins over any allow, so not even a bucket policy can grant that session a write. `ithildin alarm explain` assumes the role under a policy that allows only `logs:FilterLogEvents` on the account's host log group, `/ithildin/<environment>/host`, and denies every other action, so its session cannot reach the bucket or any other log group. The profile itself keeps the whole role, because OpenTofu and the AWS CLI use it too, so the session policy does not guard against other code running in the tool's process. A profile that names no role, or no `source_profile` to assume it from, cannot be narrowed, so the command ends for that account in one line that names this step. A profile the laptop lacks ends the command for that account in one line that names it, and `ithildin status`, `ithildin halt explain` or `ithildin alarm explain` with no `--account` still prints every other account. The named profile wins over keys a runbook step exported into the shell, so a tab holding one account's keys still reaches each account with its own role.
2. Run a command as `uv run --locked --extra ithildin ithildin <command>`, such as `uv run --locked --extra ithildin ithildin stop clear --account shadow1 --fired <entry> --reason "<why>"`. The `ithildin` extra adds what botocore needs to read a login made with `aws login`.
3. Read the one line each step prints. Each entry a person's command journals, `clear`, `stop_cleared`, `switch_pull_named`, `switch_clear_named`, `strategy_off`, `strategy_on`, `outside_fill` and `sample_opened`, names the caller's ARN, which AWS's STS gives, as `by`, and all but `sample_opened` the reason the person gave. The `stop_fired` and `stop_stored` it writes to complete a firing carry no `by`, as the latch's do not.

Before a command journals the entry it is named for, the tool asks GitHub, through `gh`, whether every release still running, and the pin the next session takes, reads that entry's kind. It refuses while one does not, because the journal halts on a kind its release does not read, and it says which release and which commit. It takes each release's commit from the record that let the digest run in the account's own bucket: shadow's deploy record under `release/deploys/`, or paper's promotion record under `release/promotions/`, whose commit the promotion job copied from shadow's deploy record. It reads the deploy record first, as the VM's start check does, and never reads another environment's bucket. A release with neither record, or whose record is not a JSON object or names another digest, no digest or no commit, refuses every command the check runs for. The line names the key of the record it found wrong, or both keys where neither is stored, and says to tell the owner. Only a hand write or a hand delete leaves any of these, so tell the owner, and write no record by hand, because the VM's start check would also accept one. A pin, or a supervisor start of a run from yesterday on that stored no clean stop, that names no digest refuses every clear that would write, and the line names its key. Only a hand write leaves either, so tell the owner rather than rewrite the record. A start's refusal ends once that run stops cleanly or is older than yesterday. A pin's ends on shadow once the next deploy pins a digest. On paper a promotion refuses such a pin, as the `check-failed` row under [When the promotion job refuses or waits](#when-the-promotion-job-refuses-or-waits) says. A GitHub it cannot reach refuses too, as [Each blob names what made it](design.md#rule-5-each-blob-names-what-made-it) asks of every writer. The two commands that stop trading, `switch pull` and `strategy off`, write their blob once STS has opened the account's session, and before they ask STS who the caller is, GitHub or the journal anything, because the blob is what stops trading. Where the session does not open, the stop writes nothing, and its line says this run wrote no stop. The session's own line names its cure, and where the login has expired or is missing, the switch written by hand needs the same sign-in, so the line adds a step only on an account with a broker: the broker's own console. Where any of them refuses or does not answer, the stop stands unjournaled, and the line says so and why. Where the journal's append itself gets no answer, the tool reads the journal once. An entry the read shows is journaled. Where the read shows none, or fails, the line says whether the stop is journaled is not known, because the append can still land. A stop's own write that gets no answer is settled the same way: the tool reads the blob, and where its stored checksum is the one of this run's body, whose random value no other run shares, the write is this run's, and the run goes on and journals it. Otherwise, since a version it finds may be one from before this run that a release may already hold, it never says the stop is in force. It says the stop may not be, and names `ithildin status`, where a version stands or a create with no answer may still land, and that it is not where none stands. Running either again once that is fixed writes and journals a stop of its own, and the version it replaces stays unjournaled.

The tool has exit codes of its own, apart from the workers' in [What each exit code means](#what-each-exit-code-means).

**Table:** The `ithildin` tool's exit codes

| Code | Meaning | What a person does |
| --- | --- | --- |
| 0 | Done, or nothing to do, with the entry that already did it named. `ithildin alarm explain` also ends with 0 where it stopped at its bound, and its last line before the closing one names the `--since` to go on from | Nothing, apart from the rerun a cut listing names |
| 1 | Refused, with what the tool found and what it wrote before it stopped. A command that reads ends with 1 where the store gave an answer a rerun will not change, such as a refusal or a session token it rejects, or holds a blob this checkout cannot read, after printing everything else | Read the line, fix what it names, and run the command again. A rerun of `switch pull` or `strategy off` that was written but not journaled writes and journals a stop of its own, and so does a rerun of `fill confirm` whose switch-off was. A pull refused over a body that cannot be read wrote nothing over a switch that stands, and a rerun changes nothing, so tell the owner. A refusal over a deploy or promotion record also says to tell the owner, and to write no record by hand. A refusal over the pin at `release/pin.json` also means telling the owner. A pull refused past a cap also wrote nothing, and its line says to clear an entry whose cause has ended, or to pull under another name, which past 32 entries must be a name that stands |
| 2 | The arguments are wrong | Run the command with the arguments the line names |
| 3 | A store, CloudWatch Logs, STS or GitHub did not answer, with what the tool wrote before it stopped. A command that reads ends with 3 where a read went unanswered or the store answered with a 5xx error, after printing everything else. A login or a profile the laptop cannot find, refresh or narrow, and a role STS does not open, send no read at all, so they end with 3 too, and each line names the profile to sign in to, to add or to set up | Sign in again with `aws login --profile <the profile the line names>` where the line says so, or add or set up the profile the line names, or check that the profile the line names may assume the role. Run the command again once it answers. A rerun goes on from what the first run wrote, and journals each entry once, apart from `switch pull` and `strategy off`, whose rerun writes and journals a stop of its own, and `fill confirm`, whose rerun does so where its switch-off was not journaled |
| 4 | The kill switch is pulled, and no entry says execution's cancels for the pull are done. The line also names any failure to journal the pull | Cancel each order still open at the broker's own console, or on shadow, whose simulated broker has no console, pull the switch again and tell the owner if that fails the same way. Then fix what else the line names |

#### The commands that read

Reading commands change nothing. They write no blob and no journal entry. They ask GitHub nothing, and STS nothing past opening the account's session. `ithildin status`, `ithildin halt explain` and `ithildin alarm explain` print one line an item. An item `ithildin status` or `ithildin halt explain` cannot read gets a line naming its key and the store's answer, while the rest still prints. `ithildin alarm explain` asks the store only for events in the shipper's form, and would print a line saying so for any other rather than stop. `ithildin halt explain` is where a person reads the journal's positions and orders for a strategy halt, since no page names them. `ithildin dashboard` shows the same items on a page in place of lines, and shows each item it cannot read in its panel with the same line.

A halt's id takes one of three forms, because there are three kinds of halt and each id is where its halt is stored. So the tool goes straight to a halt without searching for it.

1. A halt in a result belongs to one decision, as a stage's result saying why that decision cannot go on. Its id is the key of that result, `<deployment>/<run>/<decision>/<stage>`, where `<decision>` is the decision's UTC time as `YYYYMMDDTHHMMSSZ`, such as `shadow/2026-12-01/20261201T194000Z/execution/send`. A halt's reason names the decision as `2026-12-01T19:40Z`, and `ithildin status` gives the whole id on its line for the stage while that decision is the stage's latest result in its run, or a halt stored after the account's newest clear within the runs it reads.
2. A halt held in a folder is a blob of its own for the account or one strategy, which outlives a decision and lasts until a journaled release names it. An account halt's id is the halt's name, `<component>-<cause>-<timestamp>-<count>`, one name for each firing, and a strategy halt's id is `<strategy>/<name>`, because one stop writes the same name in each strategy it holds. It belongs to no single decision, so it has no result key to use.
3. An unmatched record, fill or order the journal keeps holds the account through the book's own halt and has no blob. Its id is the number of the journal entry that keeps it, such as `51`. An `outside_fill` entry the owner's record does not confirm holds the account the same way, and its id is its own number, which no `clear` ends.

Neither an account halt's name nor an entry's number names its account, so `ithildin halt clear`, and `ithildin halt explain` given an id, also take `--account`, and the tool finds the account's environment and bucket in `ACCOUNTS`, in `src/ithildinruntime/core/accounts.py`. Given a result's key, `ithildin halt clear` names the hold that decision's fault wrote, where one did, because a result's halt ends with its decision.

1. **`ithildin status [--account <a>]`** shows, for every account `ACCOUNTS` names or the one `--account` names, one line an item, each starting with the account's name:

   - whether the kill switch is pulled, and when, and each of its entries by name, with each pull's reason and its stored time and journal entry, or the tool's time marked as not journaled. It ends with 1 where the entries cannot be read, or where the journal says a pull stands under a name the body lacks
   - which strategies are switched off, and who did it and why, from the journal's entry for the switch-off that stands. Where no entry names that one, the line says so. Then run [`ithildin strategy off`](#ithildin-strategy-off---account-a---strategy-s), which journals one. That ends a close after a broker's trade, so where one is open, tell the owner first
   - the newest registered sample of each strategy: open since which session, with the word interim, or ended and why. Beside it stand the last session [the retiring check](architecture/06-runtime.md#the-retiring-check) judged, the trades and sessions so far against their bounds, the fall against its limit, and how many sessions in a row it could not measure. An earlier sample the check still judges shows on a line of its own
   - whether a loss stop has fired, why, and the `ithildin stop clear` that clears it. It leaves out a firing a process holds and could not store, which that process's own halt names. Where `stop.json` holds no firing of the account, the line says so, because execution then holds a close after a broker's trade too
   - how far each close after a broker's own trade is. The line says it is done once the strategy holds nothing and no order of the close may still fill. Otherwise it names each instrument the strategy still holds, or says why no decision closes them, such as a later switch-off, or that the journal gives no book, as while an unmatched fill holds the account. A halt that holds the close has its own line, and the line of a retired strategy's halt says that it holds no close. It also names each order of the close the broker may still fill
   - who holds the account's lease, and when it expires
   - every open halt, with its reason, its age, why it still holds, and the `ithildin halt explain` that shows it
   - each `clear` that released nothing, and why, such as a release blob that names another firing
   - every order in doubt, meaning one the broker may hold with no answer the journal has settled, with its strategy, its id, and whether it stands for the day or for the closing auction
   - the pin, and for each run from yesterday on in UTC whether it is open, stopped or halted, the digest its supervisor's starts used, and the latest result of each stage, monitoring's included, with the time the store stored it in UTC
   - the account's newest `clear` or `stop_cleared`, with the time the store stored its entry, and for each stage its first result stored in a later second, or that none was, each later one that halted, apart from a run's latest, which its run's line names, and each stored in the entry's own second, which S3 cannot place before or after it, since it gives a stored time to the second. Each such line but one for a run's latest gives the result's stored time, whether it halted and the `ithildin halt explain` that shows it. A line for a result stored in the entry's own second says so in place of its stored time, and gives whether it halted even for a run's latest. A result whose stored time cannot be read is counted neither before nor after the entry, and gets a line saying so, with whether it halted and the `ithildin halt explain` that shows it unless it is a run's latest. Its stage then names no first result, and each halt placed after the entry is still named. A result after the entry whose content cannot be read gets a line saying so. An account with neither entry says so, and so does one whose newest such entry was stored before the runs `status` reads. A stage that stored no result in those runs gets no line
   - the supervisor's last heartbeat
   - monitoring's newest ping record, which it writes before each ping to the heartbeat service
   - each level of load monitoring claimed, with its date and "no issue filed"

   Its last line names what nothing stores yet, so it cannot show it: a worker's heartbeat and restart count, the last sort's outcome for a strategy switched off, any pair leg left open since the last close, and the next gate's rows with no passing record. It also names two things of a store outage no line shows.

   1. When the last outage page went. The host's forwarder sends each process's page past the store, and monitoring's claim of its own outage page lands only where the store takes it, so a person takes the time from the page itself.
   2. Whether the store takes a key written only on an event, under an account's or a strategy's halts folder, because that write is tried again only at its next event.

   [The store outage row](halts-and-drills.md#alarms-on-storage-and-backups) says how these lines show that an outage is over.

2. **`ithildin halt explain [--account <a> [<haltid>]]`** with no id lists every open halt, of every account or of the one `--account` names, as `ithildin status` does, and each run's halt from yesterday on in UTC, which stops every new order of its run while its cancels still go out, with each restart cap record beside its run's halt, as [Read a component that reached its restart cap](#read-a-component-that-reached-its-restart-cap) says. Its last line names the `ithildin status --account <a>` that shows each stage's latest result in each run and each halt stored after the newest clear within the runs it reads, from yesterday on in UTC. This is the bare command an alarm's second line names, since a page names no halt's id. Given an id, it shows that halt, open or released:

   - for a result's halt, its stage and release, its reason, the halt it passed on, the decision's inputs, and the hold its fault wrote, if any. The id `<deployment>/<run>/<decision>/execution/send/wait-halt` names the halt an instance waiting on another's send stored beside the send's result, which the supervisor's stall alarm prints
   - for a halt held in a folder, each field its blob holds, its reason, the halt it passed on, each capture not yet stored, and whether a clear released it and whose
   - for an unmatched entry, when it was journaled, why it was kept, and its content
   - for a fill in dispute, when it was journaled, both contents with the number of the entry that holds each, and that the book keeps the first
   - for an `outside_fill` entry the owner's record does not confirm, the key of the record it waits on and why it does not count
   - for a restart, the exit status and the end of the error output, or that no restart record exists, since no code writes one yet

   Wherever it shows a strategy halt, with no id or given that halt's id, it then prints the journal's book for the whole account. A page names no position, quantity or order, because a page leaves the platform for a third-party channel, so this is the list a page's step compares the broker's site with. The command runs on the owner's laptop through the owner's own AWS session. The book's lines are:

   - each open position, by strategy and instrument, with its signed quantity
   - each working order, by strategy, with its client order id and the broker's id
   - each order with a cancel sent and not settled, with both ids, and each cancel by the broker's id not settled
   - each order in doubt, by strategy, with its client order id

   A list with nothing in it says "none". A journal with no entry says the account never traded. A journal builds no book while it holds a fill in dispute that no `clear` has released, an unmatched entry that nothing has released or brought in, or an `outside_fill` the owner's record does not confirm, so the line says why and sends the reader to the broker's site, and the halt's own line above names the entry. An account halt alone prints no book.

3. **`ithildin alarm explain [--account <a>] [--since "<YYYY-MM-DD HH:MM>"]`** prints each alarm's reason that no halt stores, for every account or the one `--account` names, without a sign-in to the VM. It reads the account's host log group, `/ithildin/<environment>/host`, where the host's log shipper copies each line a runtime unit writes to the VM's journal, as [Where an alarm's reason is read](#where-an-alarms-reason-is-read) says.

   `--since` is a UTC time, to the minute or the second. A page holds no time, so give the time the phone shows for it, converted to UTC. The read starts 5 minutes before `--since`, because a page usually reaches the phone a moment after its line, and each account's first line names that start in UTC, so a time given in the phone's own zone shows at once. With no `--since` it reads the last 24 hours and the 5 minutes before them. Each journal line it prints starts with the account's name, the line's UTC time and the unit that wrote it.

   - an `ALARM` line prints its component, its cause, its reason and its row's title
   - a `MONITORING` line prints as monitoring wrote it, with the alarm's kind, its reason and its row
   - a line the shipper cut short at its bound of 200,000 bytes, or that is not an alarm's form, prints as the group holds it

   The group holds what the shipper wrote, and the shipper withholds any run shaped like a credential, so a reason with such a run reads in full only in the VM's journal. The shipper sends each line at least once, and a line it sent twice prints once.

   After 500 events of one account it stops. Its last line before the closing one names a `--since`, to the second, whose read starts at the last event read, so a rerun goes on from there and repeats the lines of that one second. Where more than 500 events fall in one second, the line says to read that second in the VM's journal, and names the `--since` that goes on past it.

   A line reaches the group at the shipper's next pass, so a line a minute old may not be there yet, and the group keeps 30 days. A page can also arrive hours or days after its line, once the forwarder restarts or the next session starts. Each account's listing ends with a line, whether it printed lines or none. Where the page's reason is missing, that line says to run it again with `--since "<YYYY-MM-DD of the weekday before the page in UTC, Friday for a Monday> 00:00"`, in UTC, or earlier where the forwarder was down longer. It also names the VM's journal, where a line not copied yet, the shipper's own alarms and a withheld run are read. Each line that ends an account early names what to do.

   - A login that cannot open the account's session ends the account with 3, and a token AWS rejects during the read ends it with 1. Both lines name the profile to sign in to.
   - A group that does not exist, or a read the role refuses, ends the account with 1, and the line says to read the VM's journal and tell the owner.
   - A read that goes unanswered ends it with 3, and the line says to run it again or read the VM's journal.

4. **`ithildin dashboard [--port <p>]`** serves a page on the person's own laptop, at `127.0.0.1`, with a tab for each environment: shadow, paper and live. Live holds no account yet, so its tab says so. It prints the page's address, with a random token in it, and serves until Ctrl-C. `--port` names the port, and with none the system picks a free one. The page reads each account again every 60 seconds, and stops waiting for a refresh after 50 seconds. Once the reading on screen is older than two refreshes, the page says so, keeps a halted verdict halted and shows every other verdict as needing a look. The browser tab's icon is the build board's, with a dot in the colour of the worst verdict across every environment: green for healthy, amber for needing a look and red for halted, so a person sees it from another tab. An account the page could not reach counts as needing a look. The icon has no dot until a reading arrives, so a first refresh that failed leaves it plain, and so does a table of accounts that names none. The tab's title starts with the same verdict, or with "Not read" after a first refresh that failed, and is plain while the first reading loads and where no account is named. A later refresh that fails changes neither until the reading goes stale. The server sends each icon, so once it stops the page cannot load another, and the icon may stay as last drawn, which a pinned tab may show alone. The title needs no server, so it still turns to the stale verdict, needing a look unless halted. A browser may run a background tab's timers less often, which can delay that turn. `scripts/dashboard_icons.py` draws the icons from the board's. Each tab shows:

   - one verdict, worst first: the kill switch pulled or not read, the loss stop fired or not read, an open halt or a halted run, the newest decision halted, the supervisor silent for more than 60 seconds in an open run or monitoring's ping withheld, no release pinned or a pin that names no digest, so every clear refuses, a strategy switched off or its switch not read, some reads failed, no run in the last 7 days, an open run with no decision's result stored, which a weekday market holiday's run stays all day, trading, or the session ended. The page reads no decision times from the plan, so it does not tell a holiday, or a session's morning before its first decision, from a session whose decisions never ran, nor trading from a session whose later decisions never ran. The dead-man check pages a decision that never ran, and the supervisor's stall alarm does an hour after the close. A kill switch that cannot be read counts as pulled, a loss stop that cannot be read as stopping every order, and an off switch that cannot be read as halting each decision, because execution reads them so
   - what needs the person, worst first, with a command to copy where one helps: each entry of a pulled kill switch, a fired loss stop, a switch or stop that could not be read, each open halt, a halted run and each restart cap it reached, the newest decision's halt, a silent supervisor or a withheld ping, no release pinned or a pin that names no digest, in words that say what to do, with paper's case in its row under [When the promotion job refuses or waits](#when-the-promotion-job-refuses-or-waits), a strategy switched off or whose switch could not be read, each order of the newest run the broker still owes an answer or a fill, a cancel sent included, and each read that failed. The page copies no clear, because each clear checks what the page cannot see, such as every release still running reading the clear, and on live only the owner may clear. A pulled kill switch copies `ithildin status`, which names each of its entries, and a fired loss stop copies it too, which names the entry to clear and the command that clears it. A halted run older than yesterday copies `ithildin status` as well, because `ithildin halt explain` and `ithildin halt clear` read runs from yesterday on, and a halted run stores no clean stop, so the next session's start holds every strategy, which `ithildin status` names after that start
   - the newest run of the last 7 days, labelled with its own date, so a weekend still shows the session that ended last and a weekday market holiday shows its own run, whose plan holds no decision, or a line saying no decision's result is stored where the run holds none. A line counts the decisions by the worst of their stages, and a square for each decision, labelled with its time in the reader's zone while the run holds 60 or fewer, with its date only where it falls on another day than the run's first decision and each whole hour marked, takes the colour of the worst of its stages' stored results and monitoring's stored status of it, shown only where monitoring's result lists that status with the same SHA-256. Below the squares, a grid shows each stage of every decision that halted, could not be read or has not finished, and a click on a square shows or hides any decision's stages, which the page keeps across refreshes until the decision reads otherwise, so a halt that arrives after a person hid a decision shows its stages again. Hovering a halted square names each halted stage's reason and the command to run. A stage with no result, or a status monitoring has not stored yet, reads as not finished, and any state other than stored, not finished, not read or halted reads as not read, never as stored
   - the supervisor's last heartbeat, monitoring's newest ping record, whether the run's plan is stored and each load level monitoring claimed, and a list of what is stored where the page cannot read, such as the CloudWatch alarms and the dead-man check
   - each page monitoring claimed in the newest run, and whether its sent record is stored
   - the newest run's orders from the journal, with a count by state, each order's state and what has filled
   - the kill switch, each strategy's off switch, the loss stop, the lease and the open halts
   - each drill's newest record of the account's deployment, with whether it held and whether its digest is the pin's, leaving out a drill the deployment has no record of. Its key figure counts the drills that held on the pin, out of those with a record, and names how many more held on another release, such as an earlier one or, after a rollback, a later one. A gate does not count those, because it counts a drill only on the release it reads, as [How a drill counts toward a gate](halts-and-drills.md#how-a-drill-counts-toward-a-gate) says, so the count on the pin falls to 0 at each new release until the drills run again

   The page only reads. Every step it names is an `ithildin` command to copy and run, so a person still acts only through the tool. Its session can only read and list the account's bucket, because the page stays open for hours. Only the person who started it reads it: the server answers only a request whose `Host` header names `127.0.0.1` and its port and that carries the token, and every answer carries a `Content-Security-Policy` of `default-src 'self'`, so the page loads nothing from any other address. An account whose profile is missing or not signed in shows "not reached" in its own tab while the other tabs still show, and the next refresh opens its session again. The command refuses at start, with exit code 1 and one line, only where it cannot serve, such as a port already taken. The page leaves out what [#676](https://github.com/l3a0/ithildin-runtime/issues/676) keeps as its remainder: a tab for test, which reads GitHub, panels for risk at the last close and for reconciliation, the session's phase and the time of the next decision, the clears that released nothing, the last 7 sessions side by side, each execution instance's newest start record, with its restart count and why a halted start came up halted, each drill a deployment has never run, which needs `DRILLS` to name the environments that run each drill's steps, and a planned decision past its time with no result stored, which needs the page to read the plan's decision times.

#### The commands that write

Writing commands take more friction the more they can resume trading, so they are grouped by what they do to trading.

**Table:** The nineteen writing commands, grouped by what they do to trading

| # | Group | Command | What it does |
| --- | --- | --- | --- |
| 1 | Stop trading | `ithildin switch pull` | Writes a new version of the kill switch blob with a pull under its name |
| 2 | Stop trading | `ithildin strategy off` | Writes a strategy's off switch |
| 3 | Correct the record | `ithildin override` | Records a correction the book cannot work out alone |
| 4 | Correct the record | `ithildin fill confirm` | Brings a fill the platform did not send into a strategy's book, and switches that strategy off |
| 5 | Resume trading | `ithildin halt clear` | Records that a person has looked at a halt |
| 6 | Resume trading | `ithildin strategy on` | Deletes a strategy's off switch |
| 7 | Resume trading | `ithildin stop clear` | Journals the clear of a fired loss stop, then deletes its blob |
| 8 | Resume trading | `ithildin switch clear` | Ends one named entry of the switch, and deletes the switch where that entry was the last |
| 9 | Recover from a dead host | `ithildin lease clear` | Rewrites a lease another VM holds to clear its holder |
| 10 | Change the release | `ithildin pin set` | Moves an environment's pin to an earlier or a later digest, and blocks the one it replaces |
| 11 | Change the release | `ithildin pin unblock` | Removes a block record |
| 12 | Open an account | `ithildin account open` | Writes an account's opening: shadow's in its journal and its simulated broker, paper's in its journal alone |
| 13 | Record a drill's run | `ithildin drill record` | Writes one run of a drill's record, create-only |
| 14 | Hold promotion to paper | `ithildin promotion pause` | Writes the pause on promotion, which refuses every promotion to paper while it stands |
| 15 | Hold promotion to paper | `ithildin promotion resume` | Deletes the pause on promotion |
| 16 | Hold a container's restarts | `ithildin restart off` | Turns one component's restart switch off, so a crash of it takes no restart |
| 17 | Hold a container's restarts | `ithildin restart on` | Turns one component's restart switch back on, which restarts nothing |
| 18 | Open a sample | `ithildin sample open` | Opens a registered sample on paper, or with `--check` says whether it could and writes nothing |
| 19 | Open a sample | `ithildin sample withdraw` | Closes an opening the journal never held and can hold no more |

##### Stop trading

These two take a default reason and ask for no confirmation, because stopping should never be slow. No reason a person gives, blank or long, keeps the blob from landing.

###### `ithildin switch pull --account <a> --name <n>`

This is one command with a default reason, because stopping should never be slow. `--name` names the pull's entry in the switch, so a later clear of that name ends this cause and no other. A name is 1 to 64 lower-case letters, digits and hyphens that starts with a letter or a digit, and is never `unnamed`. A name outside that form, or no name, takes a name of the run's own, `pull-` and 12 hex digits, and the line prints it and why, so the pull never refuses on its name. A value that starts with a hyphen reads as another option and pulls nothing. A blank reason reads as the default. A reason longer than an entry holds, 1,000 characters, is cut to that length in the blob, which still lands, while the journal entry is refused and the line says the pull stands unjournaled.

1. The tool adds the pull to the kill switch blob under its name and writes the blob as a new version, even where the switch is already set, so each run is a pull of its own. The blob holds each entry by its name, and each entry its pulls, each with its reason, the tool's time and a random value, so two pulls never share a tag. Where no switch stands, the tool creates the blob. Where one stands, it reads the entries, writes them back with its own pull added on the tag it read, and reads again where another write landed first, so it never drops another cause's entry. The blob names no caller, because it is written before STS names the caller. The line says `holds a new version with the entry <n>`, and names any other entry that stands after `beside the entries`.
2. The tool reads the switch back. Where the version that stands no longer holds this run's pull, because a clear of that name or a write by hand took it first, it journals nothing, says to pull again if the cause still stands, and exits with code 1. Otherwise it prints `the version holding this pull was stored <time>`, in the form `ithildin status` prints, and journals a `switch_pull_named` naming the version by its tag and stored time, with the name, the random value, `by` and the reason, which defaults to one that says none was given. This doc proposes, for [#11](https://github.com/l3a0/ithildin-runtime/issues/11), that on live the operator's credential creates no journal entry, so what journals an operator's pull there is open on that issue.
3. The blob's own event wakes execution.
4. Execution reads the switch itself and cancels every resting order in the account, stamped or not, as [The kill switch is a blob](design.md#rule-10-the-kill-switch-is-a-blob) says. The platform cannot cancel an order the broker lists under an id the journal refuses, and the alarm's reason says so without the id. Cancel each order still open at the broker's own site, as the page's step says. On shadow the simulated broker has no site, so the step also says no step waits at a broker there.
5. The tool waits until two minutes after the pull's stored time, or the session's [cancel cutoff](architecture/06-runtime.md#the-cancel-cutoff) where that comes first. Then it reads the journal once for execution's `switch_done` naming this pull's version, or a version stored after it, since another cause's pull or clear writes a later version and execution's pass serves the one that stands. An entry left by an earlier version never counts. During a deploy or a VM refresh both execution instances stop together, so a pull then waits for the next start's pass, up to execution's stop of 600 seconds plus a start, and the read at two minutes can find no entry. Step 6 then names the console, as [How long a pull waits](design.md#rule-10-the-kill-switch-is-a-blob) says.
6. If that entry is not there or cannot be read, the tool tells the person to cancel at the broker's own console, or on shadow, whose simulated broker has no console, to pull the switch again and to tell the owner if that fails the same way, and exits with code 4. It reads for the entry even where the pull itself could not be journaled, and stopping the wait with Ctrl-C leaves the pull standing and names the console.

Three cases write nothing and exit with code 1. In each the line says whether the switch stays pulled. In the first two the switch stands as it was, so no write by hand is owed: on paper and live the line adds only the step at the broker's own console, and on shadow it adds nothing.

1. A switch whose entries cannot be read, such as a blob written by hand whose body looks like the named form and breaks it, takes no pull. The switch stays pulled, because no clear by name deletes it, and a rerun changes nothing. Tell the owner, who reads why. No command clears the switch out of this yet, which [#554](https://github.com/l3a0/ithildin-runtime/issues/554) carries.
2. A pull past 32 entries in the switch, or past 8 pulls under one name, says the switch stands and names the cap. Its line says to clear an entry whose cause has ended, or to pull under another name, which past 32 entries must be a name that stands.
3. Where the switch already stood when the pull tried to create it, and the read that follows is refused, the line says a clear already under way may have ended what stood, so the switch may not be pulled now, and to run `ithildin status`. Where that read gets no answer, it says the same and exits with code 3.

A pull stored past the cutoff names the console at once, and one the run reaches after its two minutes is read for without a wait. A pull that cannot be read back names the console too, since its version cannot be told apart. On an account with a broker, a pull whose own write was refused or may not have landed names the console too, apart from the first two cases above, and keeps the exit code of its failure, 1 or 3, because code 4 means a pull stands. Wherever this paragraph names the console, shadow's line says instead to pull the switch again and to tell the owner if that fails the same way, since the simulated broker has no console. Where the pull's own write was refused or may not have landed, a rerun meets the same store, so shadow's line says instead to write the kill switch blob by hand under the owner's role, the one person's credential shadow's bucket admits, under the two rules below, and in every case to tell the owner. That write is owed only where no kill switch stands or whether one does cannot be told, and the line before it says what the run's own read of the kill switch showed. A pull whose session did not open wrote nothing, and its line names no step on shadow, and the broker's own console on paper, whose broker is Alpaca, as [How to run the tool](#how-to-run-the-tool) says. Paper's broker is Alpaca, so where a pull's own write on paper was refused or may not have landed, its line says to write the kill switch blob by hand first, where no kill switch stands or whether one does cannot be told, then in every case to cancel what rests at Alpaca's own console, since cancelling at the console stops no new order.

The tool runs off the VM and raises no alarm itself. Monitoring's watch reads each journaled pull and pages where execution's `switch_done` has not come by the moment the tool reads at, so the owner hears of a pull nothing served. For a pull at or past the cancel cutoff, or one whose session the session table cannot place, where the tool names the broker's site at once, the page waits the full 2 minutes. A pull stored before the run's start, such as one overnight, counts from that start, so its page comes 2 minutes after the run starts. A pull written by hand journals no pull, so for one only the person who wrote it learns whether it was served.

Monitoring also pages once the cancels of a journaled pull are done, whoever pulled, in the words `Kill switch pulled, and its cancels are done`. The page comes within about 10 seconds of execution's `switch_done`, once, and never again in a later run that starts with the switch still pulled. A pull whose cancels end as the run stops, after monitoring's last look, brings none. It is titled `monitoring.switch-pulled` and needs no step, and the pulls of the drills and steps on this page may bring it too. No new order goes out until a person clears the switch.

Where the tool cannot run, a person pulls the switch by hand, by writing a body to the account's key `accounts/<account>/switch.json` in its environment's bucket with their own credential, which [Who pulls and clears the kill switch](architecture/07-deployment.md#who-pulls-and-clears-the-kill-switch) allows. Two rules hold.

1. Never overwrite a switch that already stands. A standing switch already stops trading, and a write over it replaces every entry it holds, so a later clear by name refuses to delete over the entries the journal still names. Where the switch stands, the person writes nothing. Where they cannot tell whether it stands, because a read was refused or got no answer, they write, since a switch never written stops nothing, while a write over one that stands still stops trading and drops only its entries, which the owner then clears.
2. Cancel any order still open at the broker's own site, on paper and live. A write that failed stops nothing, and a write that landed raises no page that says whether it was served. On shadow, whose simulated broker has no site, tell the owner.

The write journals no pull and raises no alarm, so the person tells the owner what they wrote and why, or that they wrote nothing because a switch stood. A pull that wrote nothing holds no entry in the switch, so a clear of the entries that stand ends its stop too, and the owner keeps the switch pulled until its cause ends. Such a body reads as one entry named `unnamed`, which only the owner clears. The exact commands, and how to tell whether the write landed, are [#555](https://github.com/l3a0/ithildin-runtime/issues/555)'s, which the Live step waits on.

###### `ithildin strategy off --account <a> --strategy <s>`

This writes a new version of the strategy's off switch with a default reason and journals it, because stopping should never be slow. This doc proposes, for [#11](https://github.com/l3a0/ithildin-runtime/issues/11), that on live the operator's credential creates no journal entry, so what journals an operator's switch-off there is open on that issue.

A decision that finds the off switch already set plans no orders for the strategy, as [Prepare, once per decision](architecture/06-runtime.md#prepare-once-per-decision) says. For a switch set later, execution reads the off switch right before each of that strategy's orders, abandons them, and keeps sending the account's other strategies' orders. It never reads as a target of zero, so nothing is flattened. The strategy's cancels still go out.

It refuses a strategy the account's `strategies` in `ACCOUNTS` does not name, because execution reads only those strategies' off switches. Every run writes a version of its own, over any that stands, as `switch pull` does, and journals that version. Where that write may not have landed, on an account with a broker the line also names `ithildin switch pull` and the broker's own console. Where it was refused, on an account with a broker the line names reading whether the kill switch stands with `ithildin status`, then writing the kill switch blob by hand under the owner's role, where none stands or whether one does cannot be told, and the broker's own console after it in every case, since this run reads no kill switch, and a pull under the same login meets the same refusal. On shadow either line names `ithildin switch pull` alone and says no step waits at a broker. The run keeps the exit code of its failure. Where the session did not open, the run wrote nothing, and the line names the broker's own console only on an account with a broker, as [How to run the tool](#how-to-run-the-tool) says. So a `strategy on` that read an earlier version deletes nothing, and the switch-off it missed stays. A version an earlier run left unjournaled, after a run that died between its two writes or a blob written by hand, is replaced and stays unjournaled. It writes the blob before the release check, as [How to run the tool](#how-to-run-the-tool) says.

**It ends a close.** Where the strategy still holds something after a broker's own trade, a run ends the close that trade started, and the command says so. A trade that `ithildin fill confirm` brings in as not the broker's own ends it too. Until another trade of the broker's own is confirmed, no decision closes what is left, and neither the page after a session's close nor the daily report names it as a close left open. An order of the close the broker already took may still fill, and `ithildin strategy on` refuses until it ends. Switching the strategy on again makes the next decision trade to its full target, once nothing else stops the account.

No sort is built yet, since [#306](https://github.com/l3a0/ithildin-runtime/issues/306) builds it. So today the command prints the orders the journal holds open for the strategy and says none is cancelled. Where the journal cannot be read for that list after the switch-off is journaled, the line says so, and names the broker's own console as the place to read what rests and `ithildin switch pull` as what cancels it or says to cancel it there, or on shadow names the pull alone, or says no order rests where the environment builds no broker. Execution abandons each new order of the strategy before it sends, and the kill switch cancels an order that rests. The line also says that a cancel at the broker's console alone leaves the account halted until a kill switch pull settles it. An order of a close after a broker's own trade is left to fill, and the command says so. On shadow the line names the kill switch alone, since the simulated broker has no console.

As with the kill switch, this doc proposes that the blob's event wakes execution, which takes the account's lease and makes a pass called the sort. [How a sort runs](halts-and-drills.md#how-a-sort-runs) proposes the steps of this pass.

**Table:** What the sort does to the strategy's working and in-doubt orders, as this doc proposes

| The order | What execution does |
| --- | --- |
| It adds to a position | Cancels it, journaled first |
| It reduces a position | Keeps it |
| It belongs to a pair with one leg of each kind | The pair stays whole. Execution cancels the adding leg first, and the reducing leg only once that cancel is confirmed with nothing filled |

Once [#306](https://github.com/l3a0/ithildin-runtime/issues/306) builds the sort, this doc proposes that the command reports in three steps.

1. It prints the orders resting and says execution's journaled sort decides which stay.
2. It reads the journal once, at a deadline set before the cancel cutoff, for the `sort_done` entry.
3. If the entry is there, it prints which orders went, which stayed and which were lost with a partner. If not, it tells the person to cancel at the broker's own console.

A kept order still fills unless the kill switch, which cancels every order in the account, or the broker's console cancels it before the cancel cutoff. A cancel at the console matches nothing in the journal, so each later read of the account halts until a kill switch pull settles that order.

Past the cutoff, the command says no order can be stopped and lists the adding orders that will still fill.

##### Correct the record

This changes the book and never sends an order.

###### `ithildin override --account <a>`

This records a correction the book cannot work out alone, such as a fill the broker shows and the journal lacks after an outage, or an order the platform did not send. It never sends an order.

An override names these things:

- the strategy's book it changes, or the unmatched entry it brings in
- each position or open order it changes, with the broker's evidence and, for a fill, the broker's fill id
- the book values it was built against

The command writes the override's body under the overrides prefix and a journal entry naming that blob by its SHA-256.

**Table:** What execution's next sync does with an override

| What the sync finds | What it does |
| --- | --- |
| The blob exists under the overrides prefix, its hash matches and the replayed book has not moved from the values it names | Applies it |
| The blob is not under the overrides prefix, or its hash does not match | Does not apply it |
| The replayed book has moved from the values it names | Refuses it |

A change to a strategy's position leaves that strategy off and sorted, as [A strategy is judged over a sample](design.md#a-strategy-is-judged-over-a-sample-and-runs-unchanged-through-it) says, and the command prints so.

An override brings a held cash record into the book, as the case list in design.md's `### Strategies, schedules and decisions` says.

###### `ithildin fill confirm --account <a> --entries <n,...> --strategy <s> --source broker|other --reason <why>`

Only the owner runs this, on every account. It brings fills the platform did not send into one strategy's book, so the book agrees with the broker again. An example is a sale the broker made on its own, or a share bought by hand on the broker's site. The journal keeps each such fill as unmatched, which holds the account, and a `clear` of it moves no book, so recover would halt at the next decision. The quantity and the price come from the broker's own record, so the person types neither. It never sends an order.

A person says four things.

- `--entries` names the journal entry of each fill, such as `51` or `51,52`. `ithildin halt explain --account <a>` lists each one that still holds the account. The number is also the `<n>` in `outside-<n>`, the name of the pull each fill makes, which finds a fill someone has cleared.
- `--strategy` is the strategy whose book takes them.
- `--source` is `broker` for a trade the broker made on its own, such as a forced sale, and `other` for any other.
- `--reason` says why.

**Check the strategy and the source before running it, because no command takes a confirmation back.** Deleting the owner's record halts the account instead. So first look up the fill's order at the broker's console. A client order id that starts `ith-<strategy>-` says that strategy sent it, so name that strategy, where the account still trades it. One that starts `ith-suite-` is a contract-suite run's, whose shares belong to no strategy. For that one, or for a strategy the account no longer trades, do not run this command, and wait for `ithildin override`. The command cannot always tell whose order made a fill.

It works in this order.

1. It looks for the fills in the journal. Where they are all in a book already, it writes nothing, names the entry, its strategy and its source, and goes on to step 6. So a second run never switches a strategy off again. It refuses a list that mixes fills already in with new ones, and a run that names another strategy or source than the entry does.
2. It refuses each fill the book cannot take, before it writes anything, as the table below lists.
3. It switches the strategy off as [`ithildin strategy off`](#ithildin-strategy-off---account-a---strategy-s) does, unless a switch-off that a journal entry names already stands.
4. It stores the owner's record at `accounts/<account>/releases/<sha256>.json`, which names the account, the entries, the strategy and the source. Only the owner's role can write there. Shadow and paper have no operator's role yet, and agent sessions there use the owner's login, so AWS does not stop one until [#11](https://github.com/l3a0/ithildin-runtime/issues/11) separates the logins. Until then, the rule that only the owner runs this command is what stops it.
5. It journals an `outside_fill` entry, which moves the strategy's position and cash. The fills' own holds end there, with no `clear`.
6. It prints what still stops the account, numbered in the order to clear it, each with its command.
   1. The entry of this confirmation, where its record is not stored. No `clear` ends that.
   2. Each unmatched order, unmatched fill or fill in dispute of the same trade. An order is cleared only once the broker no longer lists it as open, and a fill in dispute only once the broker's own record of the fill shows the first content. A fill someone cleared before it was confirmed is listed too, because no book holds it and recover can halt on it.
   3. Each `book_differs` hold, which a comparison with the broker left, and each `loss_unread` hold, which a decision that could not read the day's loss left. Each halted decision leaves a `loss_unread` hold of its own, and a full day has 18 decisions, so the list can be long. A `loss_unread` hold is cleared only once the owner judges that day's loss inside its stop, as [What to do about a hold on a day's loss that could not be read](#what-to-do-about-a-hold-on-a-days-loss-that-could-not-be-read) says.
   4. Every other hold.
   5. The comparison with the broker, while the kill switch still stops every order. It is done once the `stage execution/recover` line of `ithildin status` names a decision later than the time the step gives and says `succeeded`.
   6. The kill switch's entries, this trade's first. Then each pull that execution still owes for an unmatched order or fill, which it makes once no switch stands. So a trade in several fills brings one pull after another.

   A hold or a pull this trade did not cause is cleared only once its own cause has ended. `ithildin halt explain` says why a hold stands, and `ithildin status` says why a pull does.

   It also says whether the switch-off the entry names still stands, and why the strategy was switched off. Where the newest trade is the broker's own and its switch-off stands, it says that the next decision closes what the strategy still holds, even where an earlier close was declined, as [A fill is measured from the decision](design.md#a-fill-is-measured-from-the-decision-and-a-position-depends-on-a-market-it-does-not-control) says. Leave the strategy off until it holds nothing, and close nothing by hand at the broker's console. A decision that runs while the kill switch still stands plans the close and sends nothing. It pages once that the close is planned and once for each leg the switch holds. The first decision after the switch is cleared sends the close, with no second page that it is planned. To decline the close instead, run `ithildin strategy off` again. No decision then plans another order of it, an order the broker already took may still fill, `ithildin strategy on` refuses until that order ends, and nothing closes what is left. The loss stop is not on the list, so read `ithildin status` for it, and again after the next decision, which compares the book with the broker.

A run that stops at step 3 or 4 moved no book. One that stops at step 5 with no answer may have moved it, and one that stops at step 6 has. Where step 3 switched the strategy off, it stays off. Run the same command again, which goes on from what is stored and never brings a fill in twice.

**Table:** The fills `ithildin fill confirm` refuses, why, and what to do

| The fill | Why | What to do |
| --- | --- | --- |
| An entry that keeps no unmatched fill | It names nothing to bring in | Name the fill's own entry. A fill in dispute has none. [End a fill in dispute](#end-a-fill-in-dispute) says how to end one |
| For zero shares | It moves neither shares nor cash | Follow step 2 of [When an order or fill the platform did not send pulls the switch](#when-an-order-or-fill-the-platform-did-not-send-pulls-the-switch), which clears it by hand |
| Of one of the platform's own orders that has not ended | Nothing would then end that order | Run this again once the order has ended |
| Of an order the platform sent for another strategy | It is that strategy's fill | Name that strategy, where the account still trades it. Otherwise wait for `ithildin override` |
| That no record ties to an order, where another strategy sent an order in the same instrument on the same UTC day, or has one there that has not ended or that the platform gave up as lost and was for the day | It may be that strategy's fill | Look up the fill's order at the broker's console. Where it carries a client order id that names that strategy, name it in the command, where the account still trades it. Otherwise wait for `ithildin override` |
| Of an order the kill switch cancelled, where the stored broker read that says who sent it could not be read | Whose fill it is is not known | Run it again once the store answers. Where the read is gone or damaged, wait for `ithildin override` |
| In an instrument the strategy does not trade | It belongs to another book | Name the strategy that trades it, where the account has one. Otherwise wait for `ithildin override` |
| In an instrument another strategy holds | It may belong to that strategy's book | Name that strategy, where the fill is its own. Otherwise wait for `ithildin override` |
| Whose fill id another unmatched entry carries with different content | Which one the broker made is not known | Wait for `ithildin override` |
| At a price not above zero, or carrying a correction's id | An ordinary fill could not enter a book this way either. [#227](https://github.com/l3a0/ithildin-runtime/issues/227) covers corrections | Wait for `ithildin override` |
| Of a contract-suite order, or that no record ties to an order, where a contract-suite run sent one in the same instrument on the same UTC day, or has one there that has not ended | Its shares belong to no strategy | Wait for `ithildin override` |
| In an instrument a contract-suite run holds | The shares may be that run's | Wait for `ithildin override` |

`ithildin override` is not built yet, so a fill that waits for it keeps the account held. The command also refuses while a release still running, or the pin the next session takes, cannot read `outside_fill`, as [How to run the tool](#how-to-run-the-tool) says. [How a confirmed fill enters the book](architecture/05-building-blocks.md#how-a-confirmed-fill-enters-the-book) says what the platform does with the entry.

##### Resume trading

These run from the narrowest reach to the widest in the usual case: one halt, one strategy, the fired loss stop on the account's gate, then the kill switch on the whole account. A halt of all trading is account-wide, so clearing that one reaches as far as the last two.

###### `ithildin halt clear --account <a> <haltid> --reason <why>`

This records that a person has looked at a halt and why it may be left behind. It never reruns the halted decision, and the next decision runs as usual. It refuses eight things, each with a line naming what it found.

1. A firing that no list of the account's open firings shows, such as a mistyped name or one nothing has raised yet, because a `clear` of a name written early would release the halt that takes the name later.
2. A halt whose record names a capture that no key holds yet.
3. An account whose hard caps are missing or cannot be read, because the release test then releases nothing. Step 7 of [Set up the shadow environment](#set-up-the-shadow-environment) writes them.
4. A `clear` that a release still running cannot read, as [How to run the tool](#how-to-run-the-tool) says.
5. The hold after a stop with no clean-shutdown record, until the outcome match's newest record ran at or after the time the hold's blob says it was written, and has judged past every decision made by then and the hold's own `pause` entry, where one names it. The start that wrote the hold runs the match first, so this waits while a request of the stopped run is still in flight, such as an order in doubt, a cancel not settled, a day order whose decision has an acknowledged order and no stored send result, or an order on the close before thirty minutes after the close, or after the next session's close for one the broker still holds working, or while the match cannot run, whose own alarm names why. On shadow, the evening step after marketlake's sweep fills each such order, or the next decision's recover does where the close was still missing at the step's last try. A hold that a hold check that could not finish wrote waits the same way. The line names what the clear waits for and how far the match has judged. [The outcome match and the retiring check](architecture/06-runtime.md#the-outcome-match-and-the-retiring-check) says why.
6. Any clear while the newest run from yesterday on, in UTC, up to today holds a restart cap record, which names each component, until the next session's start has run, as [Read a component that reached its restart cap](#read-a-component-that-reached-its-restart-cap) says.
7. The number of an `outside_fill` entry, and the number of a fill one brought into the book, because only the owner's record confirms such an entry. The line names the record it waits on, or says there is nothing to clear, as [How a confirmed fill enters the book](architecture/05-building-blocks.md#how-a-confirmed-fill-enters-the-book) says.
8. The halt of a strategy its [retiring check](architecture/06-runtime.md#what-releases-a-retired-strategy) stopped, until the supervisor has journaled its `clear` at the first session of a newer registration's sample. After that `clear` the command stores the owner's release, for an account whose caps ask for one.

A firing already released journals nothing, and the line names the `clear` that released it and who wrote it.

A clear of a fill in dispute names its entry's number too, and [End a fill in dispute](#end-a-fill-in-dispute) says what to check first.

A clear of recover's halt does not end the hold of an unmatched record, fill or order the journal keeps. A `clear` of that entry's number, journaled after it, that passes the release test ends the entry's own hold and moves nothing into the book, so the next recover's comparison with the broker still halts on the cash, position or open order the entry stands for while the broker still shows it, until the book takes it in: a cash record through the clear's bringing it in, which [#333](https://github.com/l3a0/ithildin-runtime/issues/333) builds and defers, since none has been held on shadow or paper, a fill through [`ithildin fill confirm`](#ithildin-fill-confirm---account-a---entries-n---strategy-s---source-brokerother---reason-why), and any entry through `ithildin override`, as [Drill for an order or fill the platform did not send](halts-and-drills.md#drill-for-an-order-or-fill-the-platform-did-not-send) says.

A halt raised because S3 would not store a capture refuses the clear until the condition in [Rule 1: a write S3 refuses or does not answer](design.md#rule-1-a-write-s3-refuses-or-does-not-answer) holds. After a store outage, the store outage row of [Alarms on storage and backups](halts-and-drills.md#alarms-on-storage-and-backups) says what to read before the clear and after it, and what a clear made too early costs.

On an account that sets `release_needs_blob`, it first writes the release blob, which only the owner's role can do on a bucket built from `infra/modules/bucket`, today test's, shadow's and paper's, and on live's once [#11](https://github.com/l3a0/ithildin-runtime/issues/11) builds it from that module, and the journal entry names its SHA-256. The blob is a JSON object naming the account and the halt's id, such as `{"account": "paper-1", "firing": "51"}`, and members beside those two are not read. A strategy halt's id names its strategy, as in `chan_bollinger/supervisor-unclean_stop-20261005T193000Z-1`.

This doc proposes it as the confirmation after a stop that [A strategy is judged over a sample](design.md#a-strategy-is-judged-over-a-sample-and-runs-unchanged-through-it) asks for, and as the release of a mismatched request's halt, for [#33](https://github.com/l3a0/ithildin-runtime/issues/33).

A clear brings a held cash record into the book, as the case list in design.md's `### Strategies, schedules and decisions` says, once [#333](https://github.com/l3a0/ithildin-runtime/issues/333) builds that part, which waits until a broker the platform uses books such a record. Until then a `clear` journaled after the record that passes the release test ends its hold and brings nothing in.

###### `ithildin strategy on --account <a> --strategy <s> --reason <why>`

This journals a `strategy_on` naming the version of the off switch it deletes, then deletes it with `If-Match` on that version's tag, so a switch-off that lands after its read keeps the strategy off. A run that finds a `strategy_on` already naming the version only deletes. A delete that gets no answer is settled by reading the off switch: gone means it landed, the same version means the run deletes it again, and a later version means a switch-off landed, which the run refuses to delete. It checks that every release still running reads `strategy_on` before it writes anything, and refuses a strategy the account's `strategies` in `ACCOUNTS` does not name. It refuses three kinds of strategy.

1. A strategy with an unreleased firing of a strategy halt, naming each id, other than a halt that retired it. `ithildin halt clear --account <a> <haltid> --reason <why>` releases each firing, which ends its sort.
2. A strategy whose close after a broker's trade has an order working or in doubt, as [A fill is measured from the decision](design.md#a-fill-is-measured-from-the-decision-and-a-position-depends-on-a-market-it-does-not-control) says.
3. A retired strategy that is still closing what a broker's own trade left it. The switch-on would end that close, and the retired strategy's halt then stops every order, so the position would have no exit.

Where any other strategy is still closing and no order of the close may still fill, the switch-on ends the close, and the command says so. Once nothing else stops the account, the next decision then trades from what the strategy still holds to its full target. So to close the whole position, leave the strategy off until `ithildin status` says the close is done.

A strategy that its registration's retiring check retired can be switched on and still sends no order, because its halt stands until the first session of a newer registration's sample. `ithildin sample open` needs the strategy switched on, so refusing here would leave neither command possible. The command names that halt, and says it did not check whether `main` holds a newer registration.

On a live account only the owner may. On shadow and paper the operator may too, through a role the bucket's `off_switch_clearer_arns` names, and shadow has no operator's role until [#11](https://github.com/l3a0/ithildin-runtime/issues/11) builds it.

###### `ithildin stop clear --account <a> --fired <entry> --reason <why>`

This journals the clear of a fired loss stop, then deletes its blob, so the gate takes new orders again. Deleting the blob by hand clears nothing, because the journal keeps the firing, as [When a clear counts](architecture/06-runtime.md#when-a-clear-counts) says. It checks that every release still running reads `stop_cleared` before it writes anything. `--fired` names the entry of the firing to clear, which the reason of the "loss stop stands" halt names, so a person clears only a firing they have read. Where the firing has no blob or no `stop_stored` yet, it completes them first, as execution's settle would, and where an earlier clear's delete did not land, it deletes that blob. Where the firing that stands is not the one `--fired` names, or was journaled after the run began, by the run itself from a verdict or a blob no entry named or by a worker racing it, it stops once that firing is stored and names its entry and why it fired, and a run naming that entry clears it. Where `stop.json` holds other bytes than the cleared firing's by the time of the delete, those bytes stay and still stop new orders. The run says so, and the next run names the entry to clear. On a live account only the owner may, and on shadow and paper the operator may too.

###### `ithildin switch clear --account <a> --name <n> --reason <why>`

This ends the pulls under one name, and no other cause's pull. On paper, a clear by name waits until the owner has read a passing record of the `named-pulls` drill from shadow, which the owner lists with `aws s3 ls --profile ithildin-shadow --region us-east-1 s3://ithildin-runtime-shadow/drills/named-pulls/` and prints the newest one the listing shows with `aws s3 cp --profile ithildin-shadow --region us-east-1 s3://ithildin-runtime-shadow/drills/named-pulls/<UTC time>.json - | jq -r '.session, .digest, .held, .push'`. A passing record prints `true` for `held`. Its `push` prints `null`, because the row's gate needs no push. Until then the pull stands, and the person tells the owner, who runs the drill on shadow. It journals a `switch_clear_named` naming the version it read, by its tag and stored time, and the name, then writes on that tag with `If-Match`.

Beside the end of its cause, a clear waits for two things. Execution's cancels for the pull are done, because once the switch is deleted execution cancels nothing more. For a pull made during a session, the send of each decision already due has ended, because a send still running goes on once the switch is clear and can submit a pair's second leg alone. The command refuses for neither. The second rule of [Every kill switch pull in these steps](#every-kill-switch-pull-in-these-steps) says how to tell that both hold.

The write does one of two things.

1. Where other entries stand, the write is the switch without this entry, so the switch stays pulled, and the line says `rewrote the kill switch at` and names the entries that keep it pulled.
2. Where this entry is the only one, the write deletes the switch, which is the one write that resumes trading, and the line says `deleted the kill switch at`.

A pull that lands after the read makes the write fail, so the clear reads again and writes on the new version. A pull under the same name that lands after the clear's first read makes it refuse instead, since that pull may be for a new cause, and the line says to read why. Where that name is `unnamed`, `ithildin status` has no reason to show for a body written by hand, so the line says to read the note its writer sent the owner. A clear of a name that does not stand changes nothing, names the entries that do, and exits with code 0. A run that finds a `switch_clear_named` already naming the entry only writes. A write that gets no answer is settled by reading the switch. A switch gone after a delete means the delete landed. Gone after a rewrite means another writer deleted it, so the clear ends with code 1, names the entries it meant to leave standing, and says to tell the owner, because trading is no longer stopped by the switch. A later version that no longer holds the name means the write landed, and the line names any entries that keep the switch pulled. The same version means the run writes again, once, and a later version that still holds the name means it reads again. A second write on the same version that also gets no answer ends with code 3.

The clear deletes nothing and exits with code 1 in two cases. In each the switch stays pulled, a rerun changes nothing, and the line says to tell the owner. A clear that an earlier pass of the same run journaled, or found an earlier run had journaled on the version that pass read, stays journaled, and the line names it.

1. The switch's entries cannot be read.
2. This entry is the last in the switch, but the journal names a pull standing under a name the switch lacks, because a write by hand or a checkout from before named entries dropped that entry, so a delete would end that pull's cause too.

No command clears the switch out of either case yet. [#554](https://github.com/l3a0/ithildin-runtime/issues/554) carries a clear of every entry for them, which this release does not build. Only the owner clears `unnamed`, the entry that a switch written by hand, or by a checkout from before named entries, reads as.

The command checks that every release still running reads `switch_clear_named` before it writes anything. Where it deletes, it says whether execution journaled the pull's `switch_done`, since a clear before then leaves the broker's console to show what still rests. On a live account only the owner may clear, and on shadow and paper the operator may too.

Each write is a new version, which execution's pass reads as a fresh pull, with its own budget of 3 cancels an order. On a weekday market holiday, such as 2026-12-25 and 2027-01-01, that pass halts with "the run's plan holds no decision" and pages until the switch clears. That page follows a pull or a clear that leaves the switch pulled, and nothing rests on such a day, so it asks for nothing more.

##### Recover from a dead host

This clears the holder of a lease whose host is gone, so another instance can take the account over.

###### `ithildin lease clear --account <a>`

This rewrites a lease another VM holds to clear its holder, with `If-Match` on the tag it read, before it expires, for when a person knows the holder is gone sooner than the expiry would show. It asks EC2 whether the holder's instance is stopped or gone.

**Table:** What `ithildin lease clear` does on each answer from EC2

| EC2's answer | What the command does |
| --- | --- |
| The holder's instance is stopped or gone | Clears the lease |
| The holder's instance still runs | Refuses |
| EC2 cannot answer | Clears the lease only if the person says with `--holder-gone` that they have confirmed it another way, which the command allows only on this answer |

This doc proposes, for [#10](https://github.com/l3a0/ithildin-runtime/issues/10), that the clear's journal entry is durable before the rewrite, so a write with no acknowledgement leaves the lease untouched, and that a lease changed since that entry stays and the command reports it. [#10](https://github.com/l3a0/ithildin-runtime/issues/10) holds how, including what a rerun checks.

##### Change the release

These roll an environment back and free a blocked build.

###### `ithildin pin set --environment <e> --digest <d> --reason <why>`

This moves shadow's or paper's pin to a digest the environment took before, which is how a release is rolled back, and how it is rolled forward again. The pin, `release/pin.json`, names the digest the environment's VM takes at its next session. A session under way keeps its own digest.

It checks these things first, and writes nothing where one fails.

1. The environment holds a deploy record or a promotion record of the digest, and no block record of it.
2. `gh attestation verify` passes for the commit that record names.
3. The commit can read what the environment holds. [What no rollback may go past](#what-no-rollback-may-go-past) lists what it checks, and the checks it leaves to a person.
4. No run of the workflow that moves the same pin is unfinished, [Publish](https://github.com/l3a0/ithildin-runtime/actions/workflows/publish.yml) on shadow and [Promote](https://github.com/l3a0/ithildin-runtime/actions/workflows/promote.yml) on paper. Where one is, wait for it to end, or cancel it with `gh run cancel <run id> --repo l3a0/ithildin-runtime` and run the command again once it shows `completed`.
5. The person types the environment's name, after the command prints both digests. It then asks again what another run or command can have changed meanwhile, the journal included.

Then it writes three things in this order.

1. **The change record**, at `release/changes/<UTC time>.json`, which names both digests, who asked for the move, when and why. Where a registered sample is open on the environment, it also names the replay the move owes that sample, whose verdict waits for it, and the command prints so. A sample's record that cannot be read counts as open and holds no move back. It is written before anything moves, so every move has one. A record whose move did not land stays. The bucket keeps each version of the pin, which shows whether it did.
2. **The block record** of the digest it replaces, at `release/blocked/<digest>.json`, so no deploy re-run or promotion puts that digest back. It blocks on a move forward too, so before the pin moves back to a digest, the owner lifts its block, as [`ithildin pin unblock`](#ithildin-pin-unblock---environment-e---digest-d) says. A block that stands already keeps its own words.
3. **The pin.**

Read its last line, which says what the pin names, as far as the command could read it, and what the command left blocked. Two endings ask for a step.

1. **The pin still names a digest that is now blocked**, as after a write with no answer or a Ctrl-C, exit code 3, or a pin the store refused this login, exit code 1. The next session refuses to start and pages. Run the same command again, under the owner's role where the store refused the login, which finishes the move. To give the move up instead, read the pin with `aws s3 cp s3://ithildin-runtime-<e>/release/pin.json -`, and only while it still names that digest the owner lifts the block with [`ithildin pin unblock`](#ithildin-pin-unblock---environment-e---digest-d), and then reads the pin again. Where it names the new digest by then, a write with no answer landed late, so the move went through and nothing blocks the old digest. [Block it by hand](#block-a-digest-by-hand) where it is bad. Never lift a block a person set by hand on a bad digest. Finish the move instead.
2. **Another writer moved the pin first**, exit code 1. The pin stays where that writer put it, and this command leaves the replaced digest blocked, because that writer may rest on it. Read what the pin names now. Where that digest is good, stop. Run the command again only where it carries the fault too, because a rerun blocks it.

A run that finds the pin on a blocked digest says so in its first line, before any check. Where the 09:00 start has already refused the pin, neither finishing the move nor lifting the block starts anything. Leave the session to the next weekday's start, or while a decision of the day is still ahead, start it with `sudo systemctl start ithildin-start.service` on the environment's VM.

The owner or the operator runs it on shadow and paper. Live is no environment it knows, because only the owner moves live's pin, by hand. Today the owner's role is the only one a person can move the pin with, until [#647](https://github.com/l3a0/ithildin-runtime/issues/647) builds the operator's. Shadow's deploy job and paper's promotion job write their pins too.

###### Roll a release back during a session

The owner rolls back, or on shadow and paper the operator, in six steps. Steps 2 and 6 are paper's alone, and only the owner runs them. [A rollback is a pin to an earlier digest](architecture/07-deployment.md#rule-6-a-rollback-is-a-pin-to-an-earlier-digest) says why.

1. Pull the kill switch of every account the environment holds, one `ithildin switch pull --account <a> --name rollback` per account as `ithildin status` lists them, each started at once in a terminal of its own, since a pull on an account with a broker waits up to two minutes before it returns, or wait until the cancel cutoff has passed, so nothing is left half sent. Each pull follows [Every kill switch pull in these steps](#every-kill-switch-pull-in-these-steps), with a `--reason` that names the rollback and says that it ends once the next session's first run uses the digest the rollback put in place. Where a pull writes nothing, step 3, or on shadow route 1's merge, waits until the cancel cutoff has passed.
2. **On paper, pause promotion** with [`ithildin promotion pause`](#ithildin-promotion-pause---reason-why), with a reason that names the rollback. A set switch holds no release back, and the block the next command writes covers one digest, so without the pause that night's run could put a newer digest with the same fault on paper. No promotion writes paper's pin between 09:00 and 17:30 New York time on a weekday, so a pause set in the session lands before any run can. Where the pause cannot be written, go on, and set it before 17:30.
3. On paper, where no earlier digest may be picked, move no pin and go to [Bring a fix to a stopped paper account](#bring-a-fix-to-a-stopped-paper-account), which also says when the `rollback` entry and the pause end. Otherwise run `ithildin pin set --environment <e> --digest <d> --reason <why>` with the earlier digest, after step 1's pulls, so it reads the entries they wrote. It refuses a digest that cannot read what the environment holds, and [What no rollback may go past](#what-no-rollback-may-go-past) gives the checks it leaves to a person. Where it refuses the last digest paper may pick, because that release cannot read what paper holds, go to [Bring a fix to a stopped paper account](#bring-a-fix-to-a-stopped-paper-account) too. An entry the session or an `ithildin` command writes after the pin moves goes unread. Where it is of a kind the earlier release cannot read, that release halts at its first decision and sends nothing, and its kill switch cancels nothing. The session keeps its own digest, and the earlier release takes the next session. A VM that is lost or rebooted before the session ends refuses to start again on the blocked digest, so nothing then serves the kill switch until the next session. On shadow, route 1 of [Roll shadow back](#roll-shadow-back) may merge a revert instead. That route says what to check by hand first.
4. A switch pulled for the rollback stays set, so no session trades until it is cleared. A clear during the rolled-back session restarts trading on the release being rolled back, because that session keeps its digest. Leave each `rollback` entry until `ithildin status` shows the digest the rollback put in place, an earlier digest or a revert's, as the digest the next session's first run used. On shadow and paper, where it shows any other digest, as after a later merge deploys to shadow, leave the entry, and tell the owner which digest ran and whether its commit holds the revert. Then, under the second rule of [Every kill switch pull in these steps](#every-kill-switch-pull-in-these-steps), clear each with [`ithildin switch clear --account <a> --name rollback --reason <why>`](#ithildin-switch-clear---account-a---name-n---reason-why), by the owner, or on shadow and paper by the operator. The clear ends only the rollback's entry, so a pull another cause made stays pulled, and the clear's line names it.
5. Where the earlier digest pins another dead-man schedule or grace, set the environment's check back to it between this session's end and the next session's first decision, while step 4's entry still stands, as [Set the dead-man check's schedule](#set-the-dead-man-checks-schedule) says.
6. **On paper, lift the pause** with [`ithildin promotion resume`](#ithildin-promotion-resume) once a fix has merged and shadow has run it, as that command's first rule allows. Until then paper takes no release at all. So the rollback's dated line on the issue of the fault holds the words `promotion pause stands`, and that issue stays open until a second line says it was lifted.

###### `ithildin pin unblock --environment <e> --digest <d>`

This deletes a block record, so the digest can be deployed, promoted or pinned again. Run it for a digest blocked by mistake, before a pin goes back to a digest an earlier move replaced, and to give up a move that stopped part way, with the pin read before and after, as the first ending under [`ithildin pin set`](#ithildin-pin-set---environment-e---digest-d---reason-why) says. It prints who set the block, when and why, moves no pin, and asks nothing. A block that stands keeps its first words, so a fault found later is not in it. So before any lift, except to give up a move that stopped part way, read the block with `aws s3 cp s3://ithildin-runtime-<e>/release/blocked/<digest>.json - --profile ithildin-<e>`, every move by hand since the digest was left, the issues that name it and the owner's own notes. Case 3 of [When a release changes an order of an open sample](#when-a-release-changes-an-order-of-an-open-sample) gives the commands for the moves and the issues, for paper. With the same exception, lift no block while any of these cannot be read, or names a fault that still stands in the digest or a fix it was left to take. Where it says the digest is not blocked, check the digest. Only the owner runs it, because no other role may delete a block. Until a stray block is lifted, paper stays on its current digest, which keeps trading, and promotion stalls. Record the lift as a dated line on the issue of the fault, or where no fault set the block, on the issue that needs the digest back, or in the owner's own notes, naming the digest. The bucket keeps the deleted record as an earlier version.

##### Hold promotion to paper

A block record covers one digest, so the owner's next merge builds a new digest that can carry the same fault, and the promotion job promotes it to paper that night. A pause stops that until a person lifts it. It holds paper on the digest its pin names, which keeps trading, and changes nothing on shadow, where each merge still deploys. Of the stops a person can set, only a pause holds a release back. A halt, a set kill switch and a fired loss stop hold none, because each stands whichever release runs. So a rollback of paper sets the pause before it moves the pin, and lifts it once a fix has merged and shadow has run it. [Rule 6: a rollback is a pin to an earlier digest](architecture/07-deployment.md#rule-6-a-rollback-is-a-pin-to-an-earlier-digest) says why.

Only the owner runs these two, because the bucket's policy lets the owner's role alone write or delete the pause. They reach paper's bucket through the `ithildin-paper` profile, take no `--account`, journal nothing and ask GitHub nothing, because no release reads the pause. Only the promotion job does.

###### `ithildin promotion pause --reason <why>`

This writes the pause, `release/promotion-pause.json` in paper's bucket, naming the caller's ARN as STS gives it, the time and the reason. A blank or missing reason is a usage error, with exit code 2.

1. Expect `paused promotion to paper at release/promotion-pause.json`, with who set it.
2. Where a pause already stands, it writes nothing, exits with code 0 and says who set the one that stands, when and why. So a rerun after a write with no answer finds its own pause. Either way, where the pause holds back a fault, or stands already for another cause, put a dated line with the words `promotion pause stands` on the open issue the new cause belongs to, and keep that issue open until the pause is lifted, because the record names only the first cause.
3. Every run of the promotion job that reaches its step 8, its last read before it writes, then refuses there, under `promotion-paused`, as [When the promotion job refuses or waits](#when-the-promotion-job-refuses-or-waits) says. A run that ends before step 8, because paper already holds shadow's digest or the digest waits, reports no refusal, so it pages nothing, so a pause sends no page until shadow has a newer digest ready. The alarm `ithildin-paper-promotion-promotion-paused` pages on the first refusal and stays set while refusals keep coming within ten hours, so it may not page again on later nights. So read whether a pause stands with `aws s3 cp s3://ithildin-runtime-paper/release/promotion-pause.json -` in a tab holding paper's keys, rather than from the pages.
4. A pause that lands after a run's step 8 does not stop that run, which goes on to write paper's pin. So wait until no run is in flight, with the `gh run list` command that [Roll paper back](#roll-paper-back) gives, then read paper's pin, and where it names a digest the pause was meant to hold back, roll paper back by route 2 of [Roll paper back](#roll-paper-back), because route 1 waits on a promotion the pause refuses. During a session, route 2's pin is one of the steps in [Roll a release back during a session](#roll-a-release-back-during-a-session), which hold trading before the pin and after it, so take them all.
5. Until the owner applies `infra/paper/bootstrap` from the merge that adds the pause, no alarm exists for `promotion-paused`, so a refusal reaches the owner only through GitHub's email of the failed run, and the drift check pages the bootstrap that was not applied.

###### `ithildin promotion resume`

This lifts the pause. It reads the pause's tag, then deletes the pause on that tag, and prints who set it and why. The bucket keeps the deleted version, which records the pause after it is lifted.

1. Lift a pause only once every cause it stands for has ended. A fault has ended once its fix is on the digest the next promotion takes, which is the one shadow's pin names, and a compromised build once its recovery's own steps say to lift the pause. One pause can stand for several causes, because `ithildin promotion pause` writes nothing while one stands, so its record names the first alone. So first read the record, with `aws s3 cp s3://ithildin-runtime-paper/release/promotion-pause.json -` in a tab holding paper's keys, and then each issue that `gh issue list --repo l3a0/ithildin-runtime --state all --limit 200 --search '"promotion pause stands"'` lists, because a merge can close one before the pause is lifted. Pass over an issue whose later line says the pause was lifted, and after this lift write that line on each of the others. The owner's own notes can hold a cause that no issue does, so check those too. A cause that another procedure on this page set the pause for ends by that procedure's own steps.
2. Where no pause stands, it says so, writes nothing and exits with code 0.
3. Where someone sets the pause again between the read and the delete, it refuses with exit code 1 and the pause stands. Read the new pause's reason, and run it again only where the first rule allows.
4. The next promotion run promotes shadow's release once its other checks pass. Run [Run the promotion job now](#run-the-promotion-job-now) where paper should not wait for the night.

##### Open an account

###### `ithildin account open --account <a> --cash <c>`

An empty journal never reads as an account that holds nothing, so every decision on shadow and paper halts until its account is opened. This writes the opening once, before the account's first session, with `<c>` of cash and the command's own UTC time. On shadow it writes two halves, the journal's `opening` entry and the simulated broker's first call. On paper it writes the journal's `opening` entry alone, because the laptop cannot read Alpaca's key, and execution's first recover reads Alpaca's cash, positions and open orders and holds the account on any difference from a flat account with that cash. Only the owner runs it, once, as [Open shadow's account](#open-shadows-account) and [Give paper its broker key and open its account](#give-paper-its-broker-key-and-open-its-account) say.

1. It opens shadow's account in both halves and paper's in its journal alone, and the account table names no live account. On paper `<c>` is the cash Alpaca's dashboard shows, so a typo halts the first recover rather than trading on a wrong figure.
2. `<c>` is a decimal above zero. Anything else is a usage error, with exit code 2.
3. Run again with the same cash, it says the account is already open and writes nothing. Cash is compared by value, so `100000.00` is the same cash as `100000`. On shadow, a run cut between its two halves, or a journal that holds only its opening entry and whose broker's half was lost, has the missing half written when run again.
4. With other cash than the journal's entry 1 holds, it refuses, names that cash, and writes nothing. The bucket refuses a delete under `journal/` and `sim/`, so the way to another opening is another account.
5. Where one half has gone past its opening while the other holds nothing, it refuses, writes nothing and says to tell the owner, since a record the bucket keeps from deletion is gone, and a new opening would read as a flat account. The way out is another account, which needs its own row in `ACCOUNTS` and its grants, which `infra/modules/bootstrap/roles.tf` makes for the one account the `account` input names in its environment's `infra/<environment>/bootstrap/main.tf`, with the same `account` in `infra/<environment>/session_ready.tf`, whose page names the account, applied by the owner first.

It takes no `--reason` and asks GitHub nothing, because every release reads `opening`, so no release check stands between it and the journal.

##### Record a drill's run

###### `ithildin drill record --account <a> --drill <d> --session <YYYY-MM-DD> --outcome held|failed --note <what it showed>`

A gate counts a drill only by its record, so each run of a drill leaves one, a failed run included, apart from the sessions the command refuses, as [Record a drill](#record-a-drill) says. This writes one record of the drill `<d>` in the account's bucket, at `drills/<d>/<UTC time>.json`, create-only, as `core/drills.py` says. [Record a drill](#record-a-drill) gives the steps and the drills it records.

1. `<d>` is a short name of a drill whose steps this page gives. Any other is refused, and so is a record that leaves out `--push arrived|missing` on a drill that pages, or gives it on one that does not.
2. `--session` names the session the drill ran in, by its New York date. The record names the account's deployment and takes the digest that session's plan names, `runs/<deployment>/<YYYY-MM-DD>/plan.json`, because that is the release the drill tested, and refuses a session with no plan, a plan that names no digest, or holds another deployment, session or mode, a session with no supervisor start on the plan's release, and one where a start from the first on the plan's release on ran another release. The bucket's pin names the release the next session takes, so a merge during the session leaves it naming a release nobody drilled.
3. It refuses a note that holds what has the form of an account id, an ARN, an instance id, a UUID, dashed or not, an email address or a web address, and names what it found. A unit such as `ithildin-data@1.service` has none of these forms, and the session's own release digest is allowed. It checks the note of a session it refuses or whose plan it cannot read too, and passes over no digest where it accepted no plan of the session.
4. It names the caller by the ARN STS gives the login, and writes nothing over a record that stands.

It takes `--note` in place of `--reason`, and asks GitHub nothing, because no release reads a drill's record.

##### Hold a container's restarts

These two flip one component's restart switch, the parameter `/ithildin/<environment>/restart/<component>` in AWS Systems Manager Parameter Store. They assume the account's role under a session policy that reaches only the environment's restart switches. They refuse where the parameter is absent, because only the bootstrap's apply creates it. [Turn a container's restarts off](#turn-a-containers-restarts-off) says when to run them and what follows.

###### `ithildin restart off --account <a> --component <c> [--reason <why>]`

This takes a default reason, like a stop, because it is flipped mid-incident. `<c>` is one of `supervisor`, `data`, `alpha`, `cost`, `risk`, `portfolio`, `execution`, `monitoring` and `forwarder`. Expect a line that the switch is off, that a crash of the component now takes no restart, and that the next session's start still starts it.

###### `ithildin restart on --account <a> --component <c> --reason <why>`

A blank or missing reason is a usage error, with exit code 2. Expect a line that the switch is on and that turning it on restarted nothing.

##### Open a sample

[Open a registered sample on paper](#open-a-registered-sample-on-paper) gives the steps around these two. A session in the operator's role may run either, because the owner's merge of the registration is the approval to open.

###### `ithildin sample open --registration <name> [--check]`

This opens the sample that `src/ithildinruntime/registrations/<name>.toml` registers. It asks every question first and prints one line an answer. A line starts `holds:` where nothing stands in the way, `refuses:` where the sample may not open, and `note:` where a person should know something that refuses nothing. An answer it cannot read is a refusal. With any refusal it writes nothing and exits with code 1. With `--check` it stops there in any case, so run that on any day to see what is left.

It refuses unless all of these hold.

1. The registration is on `main`, with no declared end, and the release paper's pin names holds the same bytes.
2. The checkout that runs the command holds the release's own rules. Otherwise it names the commit to run from.
3. The session the registration names is the next one, the session before it has closed, and its run has not started. The run is due at 09:00 New York time on the day it names, when the host's timer starts it, and the command refuses from then on.
4. Paper's account runs the strategy in that release, and the strategy is switched on.
5. The kill switch is clear, the loss stop has not fired, and no halt holds the account or the strategy, other than one that retired it under an earlier registration.
6. The strategy holds no position and has no working order, and no other sample is open on the account.
7. The release's decision path is the version the registration names, and none of the strategy's cost terms is a placeholder.
8. Every alarm the sample needs is built, and each route to the phone has a passing drill, as [What a sample's opening asks of the drills](halts-and-drills.md#what-a-samples-opening-asks-of-the-drills) says.
9. The registration links the owner's acceptance of each gap an opening needs one for, which `PAPER_GAPS` in `core/registration.py` lists.
10. Every release still running reads `sample_opened`.
11. `main` holds the registration of every sample the journal opened, byte for byte, and calls none of them `never_opened`.

It also says whether a pass could be cited for the Live step, by each acceptance in `LIVE_GAPS` the registration does not link. That refuses nothing.

Then it writes two records, `opened.json` and the journal's `sample_opened`, in that order. It reads paper's pin and the hard caps again between them, and stops where either changed or the session's run has started or is due. Run again, it finishes an opening that stopped between them, or says which entry already opened the sample. It opens no sample whose `ended.json` is stored.

###### `ithildin sample withdraw --registration <name> --reason <why>`

This closes an opening that stopped after `opened.json` and was not finished before its session's run started. Until it runs, each release paper takes owes that sample a replay. It refuses while the journal holds the opening, and until the session the registration names has closed. It stores a withdrawal at `ended.json`, create-only, and run again it says when the sample was withdrawn. That registration can open no more.

#### What a command outside the stop group asks of a person

Every writing command outside the stop group does these things, apart from the eight that act on no live account. The two `sample` commands act on paper alone, so they take `--registration` in place of `--account`, and `sample open` takes no `--reason`, because the registration the owner merged gives it. `account open` opens a shadow or paper account and takes no `--reason`, `drill record` takes `--note` in place of it, and `promotion pause` and `promotion resume` act on paper's promotion rather than on an account, so they take no `--account`, and `promotion resume` takes no `--reason`. `pin set` and `pin unblock` act on an environment, so they take `--environment` in place of `--account`, `pin unblock` takes no `--reason`, and `pin set` makes the person type the environment's name on shadow and paper too. `restart off` and `restart on` write a parameter rather than journal an entry. `restart off` takes a reason of its own when none is given, so a switch is never held back by a missing word, and neither prints a plan or asks to confirm before it writes.

- They take a required `--reason`.
- They print what they will do and to which account.
- They show a live account's name in capitals.
- For a live account, they make the person type the account's name to confirm.

When there is nothing to do, a command says what it found and who acted on it, rather than quietly succeeding, so a mistyped id is visible.

### From an alarm to a command

#### What an alarm says

A page leaves the platform for a third-party channel, ntfy, on its way to the owner's phone. So a page carries no order, position, quantity, price, account figure or order id, and never the alarm's reason, which names what the one call that raised it saw and often names the book. The page says what kind of thing happened and what to do first. The reason stays where only the owner reads it, as [Where an alarm's reason is read](#where-an-alarms-reason-is-read) says. On the laptop, `ithildin halt explain` prints a halt's reason, and `ithildin alarm explain` prints the reason of every other alarm a runtime unit or monitoring writes.

Each line of a page has one job.

1. Its first line names the environment, the component and what happened, as the alarm's row title in [Every alarm and its drill](halts-and-drills.md#every-alarm-and-its-drill). An alarm whose reason may ask for a step that cannot wait, such as a cancel at the broker's site before the platform's cancel cutoff or a pull of the kill switch, adds that kind's fixed step, written once in the code and naming no order or position. Of two faults that share a row, each adds a step that says which it is. A step that asks for a pull names the kill switch entry where it is fixed. Where the entry varies, the step says to pull with no name when the reason cannot be read at once, and to clear the name that pull prints once the reason's own entry is pulled, or once the reason is read and names no entry to pull. Its title names the environment and the alarm's kind, such as `execution.legs-stand`, with nothing the alarm's scope adds, since a scope can name an order or an instrument.
2. Its second line is the command to run first, almost always `ithildin halt explain`, which lists each open halt with the command that shows it, and each recent run's halt with each restart cap record beside it, or `ithildin status` for an alarm with no halt, such as one the heartbeat service raises, whose check's description carries that line.
3. Its third line names the alarm's row in [Every alarm and its drill](halts-and-drills.md#every-alarm-and-its-drill) by its first words, with a link to its section, where each row says what to check and which writing command, if any, follows. The rows of the supervisor's, the commands' and the channel's own alarms came with [#257](https://github.com/l3a0/ithildin-runtime/issues/257), monitoring's with [#258](https://github.com/l3a0/ithildin-runtime/issues/258), and [#259](https://github.com/l3a0/ithildin-runtime/issues/259) adds the rows of the alarms it raises.

A cause that lasts pages once, then again every 15 minutes for its first hour and every hour after that, and a repeat says how many alarms of the cause arrived since it began. A second cause pages at once. A cause with no alarm for an hour has ended, and where it ended with alarms held, its own next alarm names how many were held and never paged, if it comes within two hours of the cause's last alarm. The host's journal holds every alarm line until it rotates the line out. A page longer than ntfy's 4,096 bytes is cut in its first line, so the second and third stay whole.

#### Where an alarm's reason is read

Every sentence of these pages that says what an alarm names or says, such as the legs a send's halt names, describes its reason, which a person reads in one of four places.

1. **A halt's reason** is stored with the halt, and `ithildin halt explain` prints it on the laptop.
2. **An alarm of any process but monitoring** is one `ALARM` line in the VM's journal, under the unit that raised it, which the host's log shipper copies to the environment's log group. The forwarder's own alarms, on a line it cannot read and on the day's count of pages, are `ALARM` lines under the forwarder's own unit, which it never pages.
3. **An alarm of monitoring's**, the warning on the day's count of pages included where monitoring's page reached it, is one `MONITORING` line in the VM's journal, under monitoring's unit, holding the alarm's kind, its reason and its row, which the shipper copies the same way. The overnight replay's are under its own unit, `ithildin-release-replay`.
4. **A page that AWS raises**, such as the promotion job's, drift's or session-ready's, carries the lines Terraform writes for each alarm, then the time and the reason CloudWatch gives for the alarm's change of state, such as the threshold it crossed or a drill's own words, which name no order or account figure. Where the page names a GitHub run, as the promotion job's and drift's silent page do, that run's `::error::` line holds the reason. `gh run list --workflow <workflow> --limit 5` finds the run, and `gh run view <run id> --log-failed` prints the line. Otherwise the page's `Run first:` line, or the log group it names, holds the detail.

On the laptop, `uv run --locked --extra ithildin ithildin alarm explain --since "<YYYY-MM-DD HH:MM>"` lists the lines of items 2 and 3 for every account, with no sign-in to the VM. A page holds no time, so `--since` is the time the phone shows for it, converted to UTC, and the read starts 5 minutes before it. A page can reach the phone long after its line, because the forwarder pages a backlog once it restarts and a page written outside a session once the next one starts. So where the reason is not listed, run it again with `--since "<YYYY-MM-DD of the weekday before the page in UTC, Friday for a Monday> 00:00"`, which for a page on a Monday is the Friday before, and earlier where the forwarder was down longer. Midnight UTC falls before that weekday's 09:00 New York start, so no time zone needs converting. Give the VM's `journalctl` below an earlier time the same way. It reads `/ithildin/<environment>/host`, where the shipper writes each line at its next pass and the group keeps it 30 days, as [The commands that read](#the-commands-that-read) says.

The shipper's own alarms, whose row names the shipper's lines first, are about the shipper, so read them in the VM's journal with the command their page names. The shipper copies its own lines too, but only on a pass the store accepts, so the alarm that says the store refuses reaches the group late or not at all, and the laptop's listing is no place to wait for it. Where any other line is not there yet, or is older than 30 days, or the shipper is down, or a run of it was withheld as shaped like a credential, read the VM's own journal too. On the VM, `sudo journalctl -u 'ithildin-*' --since "<YYYY-MM-DD HH:MM> UTC" --output short-iso | grep -E ' (ALARM|MONITORING) '` lists the same lines from the page's time.

The price is that a page no longer says which leg to cancel or which key failed. A person reads that on the laptop, or on the VM, before the step the page gives.

Monitoring's report after each decision, which [#11](https://github.com/l3a0/ithildin-runtime/issues/11) holds and has not built, is to end with the same summary `ithildin status` prints.

#### Keep a private strategy's sample out of public pages

An issue, a pull request, a comment, a commit message and a file of this repository are public, and so is the log of each workflow run. A strategy is private here where it has no settings file in `src/ithildinruntime/strategies/`. Its sample is the run of paper sessions it is judged over, and its registration is the file that fixes that judgement in advance, as [A strategy is judged over a sample](design.md#a-strategy-is-judged-over-a-sample-and-runs-unchanged-through-it) says. A public line about a private strategy's sample would tell a stranger what trades here, and when.

So for a private strategy these rules hold at every step of this page and of [Halts and drills](halts-and-drills.md) that files or records something in public, whether or not the step repeats them. A step that concerns only strategies this repository holds stays as written. Where a reason names no strategy, `ithildin status` lists the ones the account runs, and the rules hold where any of them is private. Where such a reason also covers a strategy held here, its session or figure goes to the owner too.

1. **No public line shows that a sample is planned, is open or has ended.** So none names its registration, its strategy, its instruments, its sessions or its dates. None says that the overnight replay found something either, because that job [replays sessions under a new release](#when-a-release-changes-an-order-of-an-open-sample) only for an open sample. And none says that no such sample is open, because a reader would learn that one had opened once the line stopped appearing.
2. **Those facts go to the owner instead**, in chat or in person. The owner keeps them outside this repository, for the sample's verdict and for each later step that asks for them.
3. **A fault in the platform is still filed here, in words that describe the fault alone.** Say what the code does wrong, and in which commit where that is known. Quote no words of a halt or of a model's output, and no setting. Where an example helps, use a test on made-up data or a strategy this repository holds. Leave out the session, the decision and how the fault was found. Where the fault cannot be told without a fact of rule 1, or only an open sample would explain the issue, tell the owner, who decides what is filed.
4. **A rollback, a pause on promotion and a lifted block keep their own steps**, and their dated lines say nothing of a sample. The owner may keep any such line in their own notes instead, whatever its cause.
5. **A row of a file here can name an instrument or a strategy**, as the files under `src/ithildinruntime/data/` and the stress moves' records do. Where only a private strategy needs the row, ask the owner where it goes before fetching or writing anything for it. A strategy that runs from a [strategy bundle](design.md#where-a-strategy-comes-from) keeps its rows in the bundle.

#### When a comparison with a replay pages on paper

After each paper session's last decision, monitoring replays the session's decisions and compares the orders paper sent with the ones the replay emits, as [How paper's decisions are judged](architecture/06-runtime.md#how-papers-decisions-are-judged) says. Three alarms ask for a step.

Before any of them, sign in with `aws login --profile ithildin-owner`. Then read the alarm's reason with `uv run --locked --extra ithildin ithildin alarm explain --account paper1 --since "<the phone's time in UTC>"`.

**The comparison found an error.** Paper sent an order its strategy would not give, sent one while a stop stood, or did not send one it would, and nothing on record says why. So the strategy stops until somebody knows the cause. The reason names each strategy and the key of the session's `replay.json`.

1. Run `uv run --locked --extra ithildin ithildin status --account paper1` first. Switch off at once each named strategy it shows on, with `uv run --locked --extra ithildin ithildin strategy off --account paper1 --strategy <s> --reason "<why>"`. For any other named strategy, pull the kill switch at once, as step 3 says, because a switch-off can end its close after a broker's trade. Clear that pull only once the fix runs on paper, or once the cause is known not to be in code. One such cause is a close paper never planned, because a halt of the strategy or an old match record held it, or a switch of the strategy ended it, as [Which records explain an order paper did not send](architecture/06-runtime.md#which-records-explain-an-order-paper-did-not-send) describes. The page that a leg of the close stays open names the halt or the record. Read it with the `ithildin alarm explain` command above, with the decision's time in UTC as `--since`. A session holding the operator's role on paper does this. The switch-off stops the strategy's new orders. It cancels none and flattens nothing. `strategy off` lists the strategy's open orders. Where it prints no list, read what is open at the broker's console. The comparison runs after the session's last decision, 20 minutes before the close, so one of them can still fill at the close.
2. Read the comparison with `aws s3 cp s3://ithildin-runtime-paper/<key> - --profile ithildin-paper`. Each decision whose `end` is `differs` names the orders at fault in its `why`. Where a `why` says an order was sent past a stop or a stored halt, tell the owner at once and pull as step 3 says, whether or not an order is open, because that release may ignore a switch-off. It may ignore a pull too. Clear no stop, the one it went past included, until the fix runs on paper or the cause is known not to be in code. [#901](https://github.com/l3a0/ithildin-runtime/issues/901) tracks what stops such a release. The file holds order ids and quantities, so it stays on the laptop.
3. Where an order at fault is still open, pull the kill switch before the [cancel cutoff](architecture/06-runtime.md#the-cancel-cutoff), 10 minutes before the close. Pull it too where the file cannot be read in time, and clear no stop until it is read. Past the cutoff, pull at once all the same, though the order may still fill. The command is `uv run --locked --extra ithildin ithildin switch pull --account paper1 --name replay-differs --reason "<why>; ends once the comparison is read and its cancels are done, and where an order went past a stop or a stored halt, or a named strategy was not shown on, once the fix runs on paper or the cause is known not to be in code"`. It cancels every open order in the account and stops all trading there. Clear it under [Every kill switch pull in these steps](#every-kill-switch-pull-in-these-steps). A cancel at the broker's console alone matches nothing in the journal, so the account halts until such a pull settles it.
4. File an issue that names the session, the decision and the kind of difference, with no order id, quantity or position, since issues are public. For a private strategy, tell the owner those three instead, and file only the fault, as [Keep a private strategy's sample out of public pages](#keep-a-private-strategys-sample-out-of-public-pages) says.
5. Switch each strategy that step 1 switched off back on with `uv run --locked --extra ithildin ithildin strategy on --account paper1 --strategy <s> --reason "<why>"` once the fix runs on paper, or once the cause is known not to be in code. One such cause is a loss stop cleared between a decision and its send, which [Which records explain an order paper did not send](architecture/06-runtime.md#which-records-explain-an-order-paper-did-not-send) describes. Where a close after a broker's trade has started for the strategy by then, wait until the strategy is flat too, because a switch-on ends the close.

**The comparison could not read an input.** The session does not read as a match, and no strategy is switched off. The reason names the first decision not compared, and the blob or the kind of input that could not be read there.

1. Read that decision's send stage with `uv run --locked --extra ithildin ithildin halt explain --account paper1 paper/<YYYY-MM-DD>/<decision>/execution/send`, with the session's date and the decision's time as `<YYYYMMDD>T<HHMMSS>Z`. Where it halted, follow the row of that halt in [Every alarm and its drill](halts-and-drills.md#every-alarm-and-its-drill).
2. Where the input is `caps.json` or a blob under `releases/` on every session, paper's monitoring role lacks the read. Tell the owner, who applies paper's bootstrap as [Grant monitoring the replay's reads](#grant-monitoring-the-replays-reads) says.
3. Where the reason names the caps file on one session alone, somebody rewrote it before the session's last decision, and no step follows.
4. Where it names the replay's own folder, read the VM's memory as [Read the VM after a memory or CPU page](#read-the-vm-after-a-memory-or-cpu-page) says.
5. Any other input on one session alone needs no further step. File an issue where the same input is unread again on a later session. Where the account runs a private strategy, tell the owner the input and the sessions instead, and file only the fault, as [Keep a private strategy's sample out of public pages](#keep-a-private-strategys-sample-out-of-public-pages) says.

**A session has no result.** The comparison never ran, or its result cannot be read, so nothing says that session's orders match. The reason names the session and the key of what is missing. On the first session after the release that turned the comparison on for paper, expect this page once for the session before, and do nothing.

1. Read the comparison's own result with `uv run --locked --extra ithildin ithildin halt explain --account paper1 paper/<YYYY-MM-DD>/<decision>/monitoring/replay`. The id is the key the reason names, without its leading `runs/` and its file name. Where it shows a halt of the comparison, follow that halt's row.
2. Where it shows a halt of the whole run, or no result, the run stopped or monitoring's unit did. Follow the page that run or that unit sent on the day.
3. Where neither explains it, file an issue that names the session. No later run compares that session again. Where the account runs a private strategy, tell the owner the session instead, and file only the fault, as [Keep a private strategy's sample out of public pages](#keep-a-private-strategys-sample-out-of-public-pages) says.

#### When a release changes an order of an open sample

Each night after paper takes a new release, a job on paper's VM replays an open sample's sessions under it, as [A new release over an open sample, on paper](architecture/06-runtime.md#a-new-release-over-an-open-sample-on-paper) says. Four alarms ask for a step. None of them stops trading, and nothing here clears a halt or a switch.

Each of these four alarms comes only for a sample, so for a private strategy the page itself is a fact for the owner alone, as [Keep a private strategy's sample out of public pages](#keep-a-private-strategys-sample-out-of-public-pages) says.

Before any of them, sign in with `aws login --profile ithildin-owner`, and read the alarm's reason with `uv run --locked --extra ithildin ithildin alarm explain --account paper1 --since "<the phone's time in UTC>"`.

**A release changes an order.** The reason says which of three cases it is.

1. **The sample has ended already.** Roll nothing back for it. Its verdict waits until a later release gives every recorded order.
2. **Paper has run a decision on this release, or on an earlier one that changed an order.** The supervisor ends the sample at its next start, and no rollback brings it back. Follow the row `A strategy's registered sample ended` in [Alarms on strategy samples](halts-and-drills.md#alarms-on-strategy-samples).
3. **Paper has run no decision on it yet.** The owner decides before 09:00 New York time, when the next session starts on the release paper's pin names.
   - **To keep the sample open**, where the owner knows of no fault in the release the reason says to roll back to, the owner pauses promotion with [`ithildin promotion pause`](#ithildin-promotion-pause---reason-why), then runs `ithildin pin set --environment paper --digest <that release> --reason "<why>"`, by route 2 of [Roll paper back](#roll-paper-back). Pick no other release for the sample, and do not go on to [Bring a fix to a stopped paper account](#bring-a-fix-to-a-stopped-paper-account), because paper is not stopped. Where the reason adds "unless that release differs too", that release's own replay has not finished, and the sample still ends if it finds a changed order. For a private strategy, route 2's dated line says nothing of a sample.
   - **Where `pin set` says that release is blocked**, the owner reads why before anything else. `pin set` blocks the digest it replaces on a move forward too, and a block keeps its first words whatever happens later. So read every move made by hand. This command prints them, oldest first, each with its time, the release paper left, the one it went to and the reason. It leaves no file on the laptop.

     ```bash
     for name in $(aws s3 ls s3://ithildin-runtime-paper/release/changes/ --profile ithildin-paper | awk '{print $4}'); do aws s3 cp "s3://ithildin-runtime-paper/release/changes/$name" - --profile ithildin-paper; done | jq -c '[.at, .replaced, .digest, .why]'
     ```

     Take the first move that left the blocked release and every move after it. For each, read the `commit` of both releases with `aws s3 cp s3://ithildin-runtime-paper/release/promotions/<digest>.json - --profile ithildin-paper`. Then `gh api repos/l3a0/ithildin-runtime/compare/<the commit paper left>...<the commit it went to> --jq .status` prints `ahead` for a move forward and `behind` for a rollback.
   - **The owner lifts that block only where both of these hold**, with [`ithildin pin unblock`](#ithildin-pin-unblock---environment-e---digest-d) and while the pause stands, and then runs the same `pin set` again.
     1. Every one of those moves went forward, and one of them set the block, meaning its time is the one the refusal gives.
     2. No reason those moves give names a fault in the blocked release or a fix paper left it to take, and neither do the owner's own notes or an issue the command below lists.

        ```bash
        gh issue list --repo l3a0/ithildin-runtime --state all --limit 1000 --search sha256 --json number,title,body,comments --jq '.[] | select([.body, .comments[].body] | join(" ") | contains("sha256:<its first 7 hex digits>")) | "\(.number) \(.title)"'
        ```

   - **In every other case the block stays**, because the blocked release may have been judged bad. That covers a rollback's block, one a person wrote by hand, and a record that is missing or cannot be read.
   - **Where `pin set` refuses for another reason**, take the step its line gives and run it again before 09:00. Where its line says to pick a later digest, to fix forward or to move no pin, move no pin, because the rollback cannot be made. A move that stopped part way is the one to finish even later, as the first ending of [its section](#ithildin-pin-set---environment-e---digest-d---reason-why) says.
   - **The owner lifts the pause** with [`ithildin promotion resume`](#ithildin-promotion-resume), unless it stands for another cause, at the first of these.
     1. Paper's 09:00 session has started on the new release, and paper's pin still names that release.
     2. Where the change was not meant, a fix has merged and shadow has run it, as route 2's last steps say.
     3. Where the change was meant, the sample has ended, for any cause. Where it ended on its size, its most trades or its longest span, first give the overnight replay two nights to settle it. It has settled once `aws s3 ls s3://ithildin-runtime-paper/runs/paper/<its first session>/monitoring/replays/ --recursive --profile ithildin-paper` lists, under `settled/`, the sample's last session with a decision, or a later one. Where two nights pass without that, whether or not a replay alarm came, the owner decides whether to lift the pause, because a release with the change on paper would leave the sample unsettled.
   - **Where nobody rolls back**, paper trades on the release, and the supervisor ends the sample after its first decision there, under `release_changed_orders`. That is the right end where the change to the strategy's orders was meant. The strategy trades on, and a new sample needs a new registration.

In every case, **read what differs** with `aws s3 cp s3://ithildin-runtime-paper/<key> - --profile ithildin-paper`, where the key is the one the reason names. The file names orders, so it stays on the laptop. File an issue that names the release, the session and the kind of difference, with no order id, quantity or position, since issues are public. For a private strategy, tell the owner those three instead, and where the change was not meant, file only the fault.

**A replay could not read a decision.** The replay stays owed, and the next night runs the session again by itself.

1. Read the session's result under the folder the reason names. Each decision whose `end` is `unread` says in `why` which input was missing.
2. Where every such decision is `unrecorded`, the session's own comparison stored no orders for it. No later release can mend that, so the sample's verdict has to say those sessions were never replayed. Record them as a dated line on [#919](https://github.com/l3a0/ithildin-runtime/issues/919), which holds the verdict. For a private strategy, tell the owner instead, and write nothing there.
3. Where the `why` names a call to the broker no stored answer meets, or a field an older file lacks, the release reads something those sessions never recorded. Tell the owner, who decides whether that release's change is worth sessions no replay can judge.
4. Where the `why` says a stage halted under this release alone, the release cannot read an older file, or halts where the session's own replay did not, or halts in other words. Tell the owner, who decides as in step 3.
5. For any other input, file an issue that names it. For a private strategy, tell the owner the input instead, and file only the fault. The page comes once for the same decisions and reasons, however many nights they last, so do not wait for a second.

**A replay nears or passes its limit of 12 hours.** The page at 9 hours changes nothing by itself. File an issue to plan a replay that runs sessions side by side or reads less for each, and record the seconds the reason gives on [#957](https://github.com/l3a0/ithildin-runtime/issues/957). For a private strategy, tell the owner the seconds instead, who decides what is filed.

**No overnight replay ran on paper's release.** The page comes from the supervisor, in a session. It stops nothing, and the replay stays owed.

1. Where paper's pin moved to the release after 07:45 New York time that morning, nothing is wrong, and the next night's replay is the first.
2. Read [#957](https://github.com/l3a0/ithildin-runtime/issues/957), and for a private strategy ask the owner too, who keeps a reason that cannot be public. Where a dated line there or the owner says the timer was turned off on purpose and its cause still stands, leave it off.
3. Otherwise open a session on paper's VM and run `systemctl list-timers ithildin-release-replay.timer`. Where it lists nothing, turn the timer on as [Turn paper's overnight replay off and on](#turn-papers-overnight-replay-off-and-on) says, or, where systemd knows no such unit, tell the owner that the VM still lacks the apply that brings it.
4. Where the timer is on, read why its tries failed with `sudo journalctl -u ithildin-release-replay.service --since yesterday --output short-iso`, whose times are UTC, and file an issue. A line that reads `the journal holds a decision of <session>, and no plan names one` means that session's plan is lost, and one that reads `the plan of <session> is none this release reads` means it is spoilt or of a format this release cannot read. No release that cannot read it can settle the sample, so record the session on [#919](https://github.com/l3a0/ithildin-runtime/issues/919). For a private strategy, tell the owner the session and the cause instead, and file only the fault.

#### When a writing command is needed

Most alarms on shadow and paper need no writing command at all. A missing bar that has since arrived, most gate refusals or a pair leg left open clear themselves at the next decision, which plans again from the book, and the person's job is to read the reason and decide whether something larger is wrong. A refusal repeats while what caused it stands. Examples are a fired stop, which `ithildin stop clear` ends, an order past `max_order_qty` or a `max_position` it adds to, an order that adds where a limit it counts toward is already past, and a pair's exit that would take net past its cap and further from zero, as [What may go out while a limit is past](design.md#rule-9-what-may-go-out-while-a-limit-is-past) says. On live, every halt holds the account until the owner clears it, and today only the halts that write a hold carry that out, as [Rule 7: a halt is final for its decision](design.md#rule-7-a-halt-is-final-for-its-decision) says.

The writing commands are for the cases the platform cannot resolve alone:

- a book that disagrees with the broker
- the causes that hold a shadow or paper account, which [A halt is final for its decision](design.md#rule-7-a-halt-is-final-for-its-decision) names: an order the platform did not send, a snapshot that cannot be stored or confirmed, a price of unstated kind and a quote that fails its age and status check
- a kill switch
- a fired loss stop
- a halt of all trading that waits for a person, as [How a sort runs](halts-and-drills.md#how-a-sort-runs) says
- any hold on live, as [Say which faults hold the account](#say-which-faults-hold-the-account) says

#### What to do about a halt on the clock

A halt on the machine's clock is one decision's on shadow and paper, and the next decision reads the clock again, so a first one needs no command there. On live it holds the account until the owner clears it, as every halt does, once the rest of that rule is built. Today no clock halt writes a hold, so it stops its own decision alone, as [Rule 7: a halt is final for its decision](design.md#rule-7-a-halt-is-final-for-its-decision) says.

**Table:** The owner's step where a halt on the clock repeats

| The reason says | Step |
| --- | --- |
| A server's answer is too old, or it has given none | Wait while that server is out. Otherwise revert the last apply or release the halts began with, and where there was none, replace the VM, because the thread that asks is stuck |
| The clock is past its bound against a server | Replace the VM, because chrony is not holding the clock. Where a newer answer of the other server puts the clock well within its bound, wait instead, because the first server or the path to it is wrong |
| No time server was asked | Roll the release back with `ithildin pin set`, because it gave a trading run a clock that measures nothing |

Replacing the VM drops the dead-man check's withhold after a refused push, so the reads [What each reason of a withheld ping asks](halts-and-drills.md#what-each-reason-of-a-withheld-ping-asks) lists come first. None of these steps waits for a time between sessions. A VM ended before its replacement serves leaves nothing on slice 1's one VM to serve a cancel or the kill switch meanwhile, so on paper look at the broker's own site for a resting order first. [Roll a release back during a session](#roll-a-release-back-during-a-session) says how that one is taken inside a session, and [#11](https://github.com/l3a0/ithildin-runtime/issues/11) has still to say how the other two are and who ends a VM.

[The time servers](architecture/03-context-and-scope.md#the-time-servers) says how each reason comes about.

#### What to do about a halt on the broker's clock

A halt whose reason says `the broker's clock read` stopped one order before it went, because the broker's time fell more than 2 seconds outside the platform's send and receive times. The order is journaled `Abandoned`, the orders after it in the plan are not sent, and no hold is written, so on shadow and paper the next decision reads the broker's clock again and needs no command. The cancel that keeps a pair whole and the kill switch still go out. [The broker's clock before each new order](architecture/06-runtime.md#the-brokers-clock-before-each-new-order) says why.

The reason names the broker's time, the platform's time when it asked, how long the answer took and the key the read is stored at. Read the `CLOCK` lines on the VM of the environment that halted next, with the `journalctl` command of step 8 of [Drill the clock's halts on shadow](#drill-the-clocks-halts-on-shadow), because the time servers tell which of the two clocks is wrong.

**Table:** The owner's step where a halt on the broker's clock repeats

| What the reason and the time servers say | Step |
| --- | --- |
| The broker's time is `ahead of` or `behind` the platform's, and the time servers hold the VM's clock within its bound | The broker's clock, or the path to it, is off, which nothing on the platform can fix. Tell the owner, who reads the broker's status page. Each decision halts before its first order until the broker's clock agrees again, so nothing needs switching off |
| The broker's time is off, and the time servers show the VM's clock past its bound too | Take the step [What to do about a halt on the clock](#what-to-do-about-a-halt-on-the-clock) gives, since the VM's clock is the one that is wrong |
| `the read of the broker's clock failed` | The broker did not answer. Take the step of the row `A breaker opened on the broker or the store` in [Alarms on the order path](halts-and-drills.md#alarms-on-the-order-path) where the breaker opened, and otherwise let the next decision read again. Where the reason says the request budget held back the broker's clock, nothing reached the broker and no breaker counts it. Take the step of the row for broker requests on one bucket past 75% of that bucket's share, in the same section, for the orders bucket |
| `the read of the broker's clock was not stored` and a store's own page | The store did not take the read. Read the send stage's halt first, whose reason says whether a pair's other leg was already cancelled, then take the step of the row in [Alarms on storage and backups](halts-and-drills.md#alarms-on-storage-and-backups) that the store's alarm names. Where the journal was down too, the order may still show `Sending`, and its `abandoned` is tried again before the next send |
| `the read of the broker's clock was not stored` with no store's page, as `is no stored read` or `keys after it are each taken` | The broker's answer is one no stored read can hold, or the decision's keys ran out. Tell the owner, and keep the halt's reason for the issue that fixes it, because the next decision may halt the same way |

#### What to do about a hold on a day's loss that could not be read

A hold under the cause `loss_unread` means the send stage could not compare the day's loss with the loss stop, so nothing says whether the stop should have fired. No command reads that day's loss yet, which [#740](https://github.com/l3a0/ithildin-runtime/issues/740) carries. The account's value on the broker's own page is no stand-in. It counts deposits, transfers and a contract-suite run's share and cash, which the day's loss leaves out, as [How the day's loss is measured](architecture/06-runtime.md#how-the-days-loss-is-measured) says, so it can hide a loss past the stop. Shadow's simulated broker has no page at all.

1. Run `ithildin halt explain --account <a>`. It lists each firing that holds the account, and each `loss_unread` firing's reason says why the loss could not be read.
2. Leave the hold standing and tell the owner. A cause that repeats, such as a recover halt on V or a contradicting bar still in its lookback, writes a new hold at each decision until it passes.
3. Once the owner judges the day's loss inside its stop, clear each `loss_unread` firing the list names with `ithildin halt clear --account <a> <haltid> --reason <why>`. A firing of another cause on the same decision, such as `book_differs`, is cleared after the check its own row in [Halts and drills](halts-and-drills.md) gives. Where the caps set `release_needs_blob`, only the owner can clear.

Where the owner cannot judge the loss, or judges it may have been past the stop, the hold stays. It refuses every new order until it is cleared.

#### Put a stored read of the broker back

Before execution gives up an order in doubt, it reads back each stored read of the broker since the order was sent. A file that is missing may be the one that showed the order, so the order stays in doubt and the account stays halted at least until the file is back. The halt, or the page of execution's start, names the first such file by its key and says the store holds nothing there. These steps are for a missing file alone. Any other fault of a file, such as altered bytes, lasts until the owner rules on the order. No clear ends the doubt, because the next lookup reads the file again.

The bucket refuses to write over a key under `runs/`, and it keeps every version. So the owner takes the version the journal names and creates the key again from it. No run of these steps is recorded yet.

1. Sign in with the owner's keys for the account's environment, as [Reach the shadow account](#reach-the-shadow-account) or [Reach the paper account](#reach-the-paper-account) says.
2. Find the SHA-256 the journal names for the file. The first command copies the journal to a folder outside the repository, and the second prints the entry that holds the key, with the file's `sha256` beside it.

   ```bash
   aws s3 sync s3://ithildin-runtime-<e>/journal/<a>/ <folder>/journal-<a>/ --exclude 'checkpoints/*'
   ```

   ```bash
   grep -rhF '"key":"<key>"' <folder>/journal-<a>/
   ```

3. List the key's versions, and download each one until `shasum -a 256` prints the SHA-256 the journal names. Where no version has it, go on to step 5, and the owner rules on the order.

   ```bash
   aws s3api list-object-versions --bucket ithildin-runtime-<e> --prefix <key> --query '[Versions[].[VersionId,LastModified,IsLatest],DeleteMarkers[].[VersionId,LastModified,IsLatest]]'
   ```

   ```bash
   aws s3api get-object --bucket ithildin-runtime-<e> --key <key> --version-id <version> <folder>/read.json
   ```

   ```bash
   shasum -a 256 <folder>/read.json
   ```

4. Create the key from the downloaded version. The bucket refuses the write without `--if-none-match`.

   ```bash
   aws s3api put-object --bucket ithildin-runtime-<e> --key <key> --body <folder>/read.json --checksum-algorithm SHA256 --if-none-match '*'
   ```

5. End the keys, as the section step 1 names says, and file an issue on what removed the file, because no process of the platform does.
6. After the next session's start, which reads the file again, run `ithildin status --account <a>`. Once its `orders in doubt:` line no longer names the order, look for the page of an order given up as `Lost`, and follow its step at the broker's site first where it came. Then clear the hold each halted run left on each strategy, with [`ithildin halt clear`](#ithildin-halt-clear---account-a-haltid---reason-why). A clear made while the line still names the order is refused. Nothing refuses one made before the look at the broker's site.

Where the line still names the order, `ithildin alarm explain` prints the reason of the start's page. One that names another missing file asks for these steps again. In any other case the order stays in doubt until a later start settles it or the owner rules on it.

#### What to do away from a computer

Away from a computer, the fallback is the runbook's: cancel at the broker's own app, and journal it with `ithildin override` once back. A page or a phone app that runs these commands waits for evidence that the command line is not enough.

#### What all of this costs

The price has four parts.

1. A tool to build and test.
2. A drill for each writing command on a paper account before the paper gate, which the runbook on [#11](https://github.com/l3a0/ithildin-runtime/issues/11) adds to [Every alarm and its drill](halts-and-drills.md#every-alarm-and-its-drill).
3. CloudTrail's data events on eleven prefixes.
4. Two credentials outside the VM, the owner's behind a hardware key and the operator's a short-lived principal of its own, neither with a long-lived secret in a file.

### Steps the owner takes once per account

#### Confirm an alarm email subscription

An alarm's email subscription sends nothing until it is confirmed. The owner confirms it by hand, once per account, in place of clicking the emailed link. [Which accounts send the email](architecture/07-deployment.md#which-accounts-send-the-email) says which accounts need it, and [How the email route is set up](architecture/07-deployment.md#how-the-email-route-is-set-up) says why the command replaces the link.

Every command below runs under the owner's credential, signed in to the account that holds the topic. `<region>` is the region the topic's ARN names. The address is typed only at the command line, so it enters no tracked file and no OpenTofu state, as [How the email route is set up](architecture/07-deployment.md#how-the-email-route-is-set-up) says.

1. Subscribe the address with `aws sns subscribe --region <region> --topic-arn <topic ARN> --protocol email --notification-endpoint <address>`, where `<topic ARN>` is the account's alarm topic, which on the test account is `ithildin-test-alarms`, on shadow's `ithildin-shadow-alarms` and on paper's `ithildin-paper-alarms`. It prints `pending confirmation` in place of the subscription's ARN, and SNS emails the address a confirmation link.
2. Copy the emailed link's address without following it, and take the value of its `Token` parameter. AWS's [Subscribe](https://docs.aws.amazon.com/sns/latest/api/API_Subscribe.html) page says a token is valid for two days, and the [email notifications](https://docs.aws.amazon.com/sns/latest/dg/sns-email-notifications.html) page says SNS deletes a subscription still unconfirmed after 48 hours, so a token older than that means starting again at step 1.
3. Run `aws sns confirm-subscription --region <region> --topic-arn <topic ARN> --token <token> --authenticate-on-unsubscribe true`, as AWS's [ConfirmSubscription](https://docs.aws.amazon.com/sns/latest/api/API_ConfirmSubscription.html) page describes. It prints the subscription's ARN.
4. Run `aws sns get-subscription-attributes --region <region> --subscription-arn <subscription ARN>` and check that `ConfirmationWasAuthenticated` reads `true`. If it does not, the subscription was confirmed by the link instead. Remove it with `aws sns unsubscribe --region <region> --subscription-arn <subscription ARN>` and start again at step 1.

To move the email to another address, subscribe and confirm the new address by steps 1 to 4 first. Then find the old subscription's ARN with `aws sns list-subscriptions-by-topic --region <region> --topic-arn <topic ARN>` and remove it with `aws sns unsubscribe`, so the topic always has at least one confirmed subscription. Last, run the drill row for an email subscription on that account. The same `aws sns unsubscribe` command ends a subscription on purpose.

The drill rows for an email subscription under [Drills with no alarm](halts-and-drills.md#drills-with-no-alarm) read the subscription's `ConfirmationWasAuthenticated` attribute and expect `true`.

#### Write the session-ready route's address

The session-ready check's two alarms post to the environment's push topic, whose name is its only password. OpenTofu reads every attribute of a resource it manages into its state, so `infra/modules/session_ready` manages neither the route's API destination, which holds the address, nor its connection. The owner creates both by hand, once per environment and before the first apply that instantiates the module, so the address enters no tracked file and no OpenTofu state, as [What the session-ready check catches](architecture/07-deployment.md#what-the-session-ready-check-catches) says.

Every command below runs under the owner's credential, signed in to the environment's account. `<e>` is the environment's name, and `<region>` the region the apply instantiates the module in. Before step 1, and before moving the address, check that `aws sts get-caller-identity --region <region> --query Account --output text` prints that environment's account, so the address never lands in another's.

1. Create the connection with `aws events create-connection --region <region> --name ithildin-<e>-push --authorization-type API_KEY --auth-parameters '{"ApiKeyAuthParameters":{"ApiKeyName":"X-Ithildin-Route","ApiKeyValue":"ithildin-<e>-push"}}'`. ntfy's public topic needs no key, and EventBridge's connection needs one, so this key only names the route and is no secret. The command prints the connection's ARN.
2. Read the topic's address without echoing it, with `read -rs address`, so it stays out of the shell's history, and create the destination with `aws events create-api-destination --region <region> --name ithildin-<e>-push --connection-arn <connection ARN> --invocation-endpoint "$address" --http-method POST --invocation-rate-limit-per-second 1`, then `unset address`. It prints the destination's ARN. Anyone who may read EventBridge's settings in that account can read the address, and CloudTrail records the call that set it.
3. Hand the destination's ARN to the apply that instantiates the module in that environment, which [#323](https://github.com/l3a0/ithildin-runtime/issues/323) provides on shadow, as the module's `push_destination_arn`, from where that apply keeps its untracked inputs, because the ARN names the account. On shadow that is the `shadow` GitHub environment's `SHADOW_PUSH_DESTINATION_ARN` secret, as [Set up the shadow environment](#set-up-the-shadow-environment) says, and on paper the `paper` environment's `PAPER_PUSH_DESTINATION_ARN`, as [Start paper's VM after the first promotion](#start-papers-vm-after-the-first-promotion) says.
4. Once the apply has run, run the drill row for the push topic in [Drills with no alarm](halts-and-drills.md#drills-with-no-alarm), which sends a push through the route and checks that it names this environment's topic and never another environment's or marketlake's. After every apply that creates a deployment's schedule alarm, check the alarm once two full hours after the next weekday's due time have passed, which leaves CloudWatch time to read the due hour's 0 and the pulse beside it. CloudWatch evaluates an alarm that spans more than a day once an hour, on data up to the top of the hour, at a minute it does not state. Run `aws cloudwatch describe-alarms --region <region> --alarm-names <prefix>-session-ready-<deployment>-schedule --query 'MetricAlarms[0].StateValue' --output text`, where `<prefix>` and `<deployment>` are the module's `name_prefix` and `deployment` as the apply set them. A new alarm with no pulse yet may page once before then, or not at all. Any answer but `OK` fails the check. `ALARM` means the schedule writes nothing and the alarm will not page again, so the runbook row "The session-ready check's schedule stopped writing" applies, and `None` means the name or the region is wrong.

To move the address to another topic, run `printf '%s' "$address" | aws events update-api-destination --region <region> --name ithildin-<e>-push --invocation-endpoint file:///dev/stdin` after the same `read -rs address`, then `unset address`, then the drill row again.

#### Set the dead-man check's schedule

Each deployment's check on healthchecks.io runs by cron expression in the `America/New_York` zone, and `runtime/deployment.py` pins the expression beside the deployment, such as `0,20,40 10,11,12,13,14,15 * * 1-5` for shadow, every 20 minutes from 10:00 to 15:40 on weekdays. The owner sets the check's schedule to that expression by hand when creating the check, and its grace to 16 minutes, which is `HEARTBEAT_GRACE` in `runtime/supervisor/deadline.py`. healthchecks.io's default is an hour, and monitoring withholds its pings for an hour after a refused push so the check goes down, which works only while the grace is shorter. A release that moves `HEARTBEAT_GRACE` changes this sentence, and once it reaches an environment the owner sets that environment's check to the new grace, as with the schedule. A pull request that moves the pin cannot merge without the change to the pin, since `tests/test_schedules.py` fails a release whose schedules give another one. Once that release reaches an environment, which a merge does on shadow first and on paper at the next promotion, the owner sets that environment's check to the new expression. The price is the window between the release's first run and the hand step, in which the check expects pings at the old times and may page once.

A rollback moves the schedule too. A release from before the drill strategy decided every 20 minutes pins `40 15 * * 1-5` and a grace of 45 minutes, and pings at 15:40 each session. Under the 20-minute schedule its check goes down at 10:16 each session and stays down until that release's next ping, 15:40 on a full day, and while it is down a dead VM sends no new page. So where a rollback pins a digest whose `runtime/deployment.py` and `runtime/supervisor/deadline.py` give another expression or grace, set the environment's check back to those, after the last session on the newer digest ends and before the first decision of the first session on the older one. `git show <its commit>:src/ithildinruntime/runtime/deployment.py | grep -n CHECK_CRON` shows the expression and `git show <its commit>:src/ithildinruntime/runtime/supervisor/deadline.py | grep -n HEARTBEAT_GRACE` the grace, and the deploy or promotion record names the commit.

#### Turn the drift check on

The drift check plans each account's roots every 15 minutes and pages the owner on a difference or on a missing result, as [How the drift check runs](architecture/07-deployment.md#how-the-drift-check-runs) says. These steps turn it on. Take steps 1 to 5 once per environment, test first, then steps 6 and 7. `<e>` is the environment's name and `<E>` the same name in capitals.

From the merge that adds the check until step 5 sets an environment's secrets, that environment's job fails every 15 minutes at its step that refuses an empty secret, and GitHub mails the owner each failure. To stop the mail, run `gh workflow disable drift.yml --repo l3a0/ithildin-runtime` after the merge, take steps 1 to 5 for all three environments, and run `gh workflow enable drift.yml --repo l3a0/ithildin-runtime` just before step 6, since GitHub runs no disabled workflow. Each environment's missing-result alarm stays set from its step 1 until step 6. Where test is turned on alone first, its step 6 needs the workflow enabled, and the jobs of shadow and paper fail and mail again until their own step 5.

1. Apply the environment's bootstrap under the owner's credential, as [Set up the test environment](#set-up-the-test-environment), [Set up the shadow environment](#set-up-the-shadow-environment) or [Set up the paper environment](#set-up-the-paper-environment) says: `infra/test/bootstrap`, `infra/shadow/bootstrap` or `infra/paper/bootstrap`. It creates the role `ithildin-<e>-drift`, its log group, its two alarms, and the state bucket's policy, which from then on refuses every principal but the owner's role, the roles that apply and the drift role. Shadow's bootstrap asks for `push_destination_arn`, the destination's ARN that [Write the session-ready route's address](#write-the-session-ready-routes-address) made, which routes the two pages to shadow's push topic. On shadow and paper, apply the saved and checked plan as [Check a plan before an apply](#check-a-plan-before-an-apply) says. Note the `drift_role_arn` output. The alarm on a missing result pages soon after this apply, because no run has sent `Ran` yet, and step 6's first complete run clears it.
2. Apply the data bucket's new policy, which admits the drift role to the bucket's settings and refuses it every object. On test, the merge's `tofu apply (test)` job applies it. On shadow and paper, the owner applies `infra/shadow/bucket` or `infra/paper/bucket` again from `main`, with the `init` that environment's setup section gives and the saved and checked plan of [Check a plan before an apply](#check-a-plan-before-an-apply). On shadow, once paper's promotion job is on, that plan takes `-var-file=$HOME/.config/ithildin-runtime/shadow-bucket.tfvars`, without which it removes paper's promotion reads. Expect the bucket's policy alone to change, in two places: the drift role's ARN joins the list in `RefuseUnlistedPrincipals`, and the statement `RefuseConfigurationReadersAllButTheSettingsReads` is added. Answer no to any other change. The store check refuses that change and names it, as it names every change to the bucket's policy, and this one is a read grant, so ask the owner in chat, naming the drift role and both statements, and only on the owner's yes give it the `--override` that section describes, naming [PR #671](https://github.com/l3a0/ithildin-runtime/pull/671).
3. Put each account's updated service control policy in place by [Change an account's service control policy](#change-an-accounts-service-control-policy), which adds the drift role to the roles nobody but the owner may rewrite.
4. Run `DRY_RUN=1 scripts/setup-repo.sh l3a0/ithildin-runtime`, then the same without `DRY_RUN`. It creates the `<e>-drift` GitHub environment, limited to `main` with no reviewer.
5. Set the environment's secrets with `gh secret set --env <e>-drift <name>`, which asks for each value, so none enters the shell's history. Each value is the one the environment's apply jobs already plan with.
   1. `AWS_<E>_DRIFT_ROLE_ARN`, step 1's `drift_role_arn`.
   2. `TF_STATE_BUCKET_<E>`, the state bucket's name.
   3. On shadow and paper, `<E>_LAKE_BUCKET` and `<E>_PUSH_DESTINATION_ARN`.
   4. On shadow, `SHADOW_PROMOTION_PRINCIPAL_ARNS`, the list in `~/.config/ithildin-runtime/shadow-bucket.tfvars` that step 2 applies `infra/shadow/bucket` with, written as JSON, such as `["<the role's ARN>"]`, or `[]` until paper's promotion job is on. Once [Turn paper's promotion job on](#turn-papers-promotion-job-on) has run, set it again to that file's list, or every run reports paper's promotion reads as a difference.
6. Run the check with `gh workflow run drift.yml --repo l3a0/ithildin-runtime`, and read the summary of the job of each environment turned on, `Drift check of <e>: pass: compared` and the number of roots. A summary that says `differences:` found a difference outside an apply, which the found alarm pages, and the report in the log group names each one. A merge that changed a bootstrap or a bucket root the owner has not yet applied from the laptop is such a difference, until that apply. A summary that says `no result:` names the reason and, where it stopped at a root, that root. Where the report in the log group holds a `No result:` line, any lines under it give the failing tool's last lines, or the traceback where a tool's answer could not be read. The job of an environment not yet turned on fails, as above.
7. Run the drill rows for a drift check that found a difference, in [Alarms on deployment and release](halts-and-drills.md#alarms-on-deployment-and-release), and for a scheduled check's missing result, in [Alarms on operations](halts-and-drills.md#alarms-on-operations), on test first.

#### When the drift check finds a difference

The found page names the account's log group `/ithildin/<e>/drift`, which holds a report for each run, one every 15 minutes. Read from an hour before the page with `aws logs tail /ithildin/<e>/drift --profile ithildin-<e> --region us-east-1 --since <an hour before the page's time>`, giving the time in UTC, as `2026-01-01T09:00:00Z`. Each root's line is followed by what differs in it. A root line that ends `, while an apply is in flight` paged nobody, so skip it. A report that holds a `No result:` line comes from a run that could not finish, and so does a page where no report names a difference, because that run could not write its report. [When the drift check reports no complete run](#when-the-drift-check-reports-no-complete-run) says what to do with such a run. A difference above a `No result:` line was compared in full, and pages like any other. Each kind below is put right a different way.

1. **A resource changed by hand.** Change it back by hand, or apply the root from `main` again. On shadow and paper, record the change as a dated line on [#643](https://github.com/l3a0/ithildin-runtime/issues/643). A root the `Infra` workflow applies, such as `infra/test`, `infra/shadow`, `infra/paper` or `infra/paper/vm`, is applied by `gh workflow run infra.yml --repo l3a0/ithildin-runtime --ref main`. A bootstrap or bucket root is applied from the laptop, with that root's `init` and `apply`, as test's [Set it up, before the merge that adds it](#set-it-up-before-the-merge-that-adds-it) step 5, shadow's [Change a role's grant or the bucket's settings](#change-a-roles-grant-or-the-buckets-settings) and paper's [Change a role's grant or the bucket's settings on paper](#change-a-roles-grant-or-the-buckets-settings-on-paper) say. A change line under a bootstrap or bucket root is either this kind or the next, and an apply from `main` puts right both. An apply that puts back a hand change to the runtime bucket is refused by the store check, so check that each refused line names an address the drift report lists, and give the `--override` that [Check a plan before an apply](#check-a-plan-before-an-apply) describes, only as its rule for a line under the check's heading allows, with a reason naming the drift page's time rather than a pull request. Record a laptop apply made with the check's `--override` as step 5 of that section says, on [#643](https://github.com/l3a0/ithildin-runtime/issues/643) in place of the pull request's issue.
2. **A merged change that was not applied.** A change to a bootstrap or bucket root pages until the owner applies it from the laptop, as the sections in step 1 say. A job that failed at a check is put right as [Re-run a failed apply on shadow](#re-run-a-failed-apply-on-shadow), step 3 of [Clear a lock a failed apply leaves on paper](#clear-a-lock-a-failed-apply-leaves-on-paper) or that check's own section says.
3. **A VM group or a VM off the newest version.** Clear it as [Clear a failed VM rollout](#clear-a-failed-vm-rollout) says for shadow, or [Clear a failed VM rollout on paper](#clear-a-failed-vm-rollout-on-paper) for paper. Applying the root again does not clear a group on an older version, because after a rollback the next apply sees no change. Where no change was at fault, as after a drill's rollback, a newer merge that changes the VM clears it, or a revert and the change merged again. A line saying the group or its launch template is gone is kind 1, which an apply puts right.
4. **A stale lock.** The line names the lock file and the root's folder. In a tab holding that account's keys, read the lock with `aws s3 cp s3://<state bucket>/<lock file> -`, and go on only once its `Who` shows that no apply holds it, the owner's laptop included. On test, shadow, paper and paper's VM, clear it as [Clear a lock a failed apply leaves](#clear-a-lock-a-failed-apply-leaves) and its sections [on shadow](#clear-a-lock-a-failed-apply-leaves-on-shadow), [on paper](#clear-a-lock-a-failed-apply-leaves-on-paper) and [on paper's VM](#clear-a-lock-a-failed-apply-leaves-on-papers-vm) say, taking the lock's ID from what was just read. On a bootstrap or bucket root, run `tofu -chdir=<root's folder> force-unlock <ID>` after that root's `init`.

The found alarm stays set up to seven hours after the last run that found a difference, and while it is set a second difference sends no new page. So read the report each day until the alarm reads `OK`.

#### When the drift check reports no complete run

The missing-result page names the bound in `infra/drift.json` and the account's log group. An account's job that cannot finish fails. Where its report holds a `No result:` line, any lines under it give the failing tool's output or a traceback. Otherwise that job's line in the run's summary, or the job's log where the summary has none, says why. `gh run list --repo l3a0/ithildin-runtime --workflow drift.yml --limit 100` lists the runs, and `gh run view <run id> --repo l3a0/ithildin-runtime` lists a run's jobs and how each ended. Each run holds one job per account, named `drift check (<e>)`, and the paged account's job could not finish where it failed, timed out or was cancelled. Put the cause right, then run `gh workflow run drift.yml --repo l3a0/ithildin-runtime`, and expect its line `Drift check of <e>:` to say `pass:`, or `differences:` until the kinds in [When the drift check finds a difference](#when-the-drift-check-finds-a-difference) are put right. A schedule that does not run leaves no run in that list. `gh api repos/l3a0/ithildin-runtime/actions/workflows/drift.yml --jq .state` prints `active`, or a state starting `disabled` where the workflow is off. While the paragraph before step 1 of [Turn the drift check on](#turn-the-drift-check-on) holds it off, the page is expected, and it clears at step 6's first run whose line `Drift check of <e>:` says `pass:` or `differences:`. Otherwise `gh workflow enable drift.yml --repo l3a0/ithildin-runtime` turns it on, and `gh workflow run drift.yml --repo l3a0/ithildin-runtime` runs it at once. Where it prints `active` and no run is newer than the bound, GitHub is not running the schedule, and `gh workflow run drift.yml --repo l3a0/ithildin-runtime` runs the check once, which clears the page where that run's line `Drift check of <e>:` says `pass:` or `differences:`, until the bound passes again.

Where the output says the drift role is `not authorized to perform` a call, AWS refused it a read. Each run then stops at the root it could not read, so it reports no change made by hand in that root or a later one. A report can list several refused calls, and can break a phrase across two lines. Put each one right by its cause.

1. **The refusal says `explicit deny`.** A policy refuses the role that call, and no grant clears it. Never loosen a deny that keeps a secret or stored data from the role. Change the resource instead. Any other deny is changed where `infra/` declares it, and applied as that file's own section says.
2. **`main` already grants the call on the resource the line names.** The environment's pinned policy says so, `drift.json`, which is in `infra/modules/bootstrap/tests/policies/<e>/` for shadow and paper and in `infra/test/bootstrap/tests/policies/` for test. The grant is merged and not applied. Apply that environment's bootstrap from `main`, as [Change a role's grant or the bucket's settings](#change-a-roles-grant-or-the-buckets-settings) says for shadow, [Change a role's grant or the bucket's settings on paper](#change-a-roles-grant-or-the-buckets-settings-on-paper) for paper, and step 5 of [Set it up, before the merge that adds it](#set-it-up-before-the-merge-that-adds-it) for test.
3. **Nothing grants the call on that resource**, though another resource may have it. Grant it in `infra/modules/drift/main.tf`, on the resource the line names, or on `*` where AWS takes no narrower one. Never grant a call that returns a secret or stored data. Where a bootstrap declares the resource, add the call to `tests/test_drift.py` too, because its test missed it. Once that merges, apply the bootstrap in every account whose pinned `drift.json` changed, as cause 2 says.

Then run the check again. A run that still says `no result:` may have met a refusal in a later root, so read its report afresh.

#### Turn the log store on

The host's log shipper writes each platform unit's lines from the host's journal to the environment's CloudWatch Logs group, under the fifth rule of [A release is checked where it runs](design.md#a-release-is-checked-where-it-runs-and-nothing-heals-by-hiding-a-fault). Take steps 1 and 2 once on shadow, then once on paper, from the pull request that adds the shipper, before it merges. A VM whose bootstrap lacks the shipper's role fails its `credentials` step on each 15-minute run, which pages through that step's own handler, so the bootstrap goes first.

1. Apply the environment's bootstrap from the pull request's branch under the owner's credential, as [Set up the shadow environment](#set-up-the-shadow-environment) or [Set up the paper environment](#set-up-the-paper-environment) says. It creates the log groups `/ithildin/<e>/host` and `/aws/imagebuilder/ithildin-<e>-vm`, each kept 30 days, the role `ithildin-<e>-shipper`, which may only make streams and write lines in the first, and the VM role's grant to assume it. It also narrows the image build's role to writing lines in the second group, so run no image build between this apply and the merge.
2. Read each group's retention with `aws logs describe-log-groups --log-group-name-prefix /aws/imagebuilder/ --profile ithildin-<e>`. A group named `/aws/imagebuilder/ithildin-<e>-vm-<key>`, which an image build made before step 1, has no retention, and nothing writes it again. Delete each one with `aws logs delete-log-group --log-group-name <name> --profile ithildin-<e>` once nothing in it is needed.
3. Once the pull request merges, run the same root's `init` and `plan` from `main`, and expect no changes.
4. After the next image build, read `aws logs describe-log-streams --log-group-name /aws/imagebuilder/ithildin-<e>-vm --profile ithildin-<e>` and expect a stream from that build. A build whose log is missing there wrote nowhere, and its own result in EC2 Image Builder says why.
5. After the next VM boots, read the shipper's streams with `aws logs describe-log-streams --log-group-name /ithildin/<e>/host --profile ithildin-<e>`, and expect one for each runtime unit, named `<unit>/<boot id>`. The shipper says its fill, its lag and the lines it ships each second every minute in its own unit's lines, which `journalctl -u ithildin-shipper.service` on the VM shows too.

To stop the shipper at once, as when a line carries a credential the withholding missed, follow these five steps. The run goes on throughout, since the shipper is no part of it.

1. Open a Session Manager session on the VM as [Work on shadow's VM](#work-on-shadows-vm) says, and run `sudo touch /var/lib/ithildin/shipper.stop`. The shipper's unit names this file, so no start passes until a person removes it, the morning start's and a reboot's included.
2. Run `sudo systemctl kill --signal=SIGKILL ithildin-shipper.service; sudo systemctl stop ithildin-shipper.service`. It ends the shipper with no further write and cancels the restart systemd would make on its own 30 seconds later. A plain `systemctl stop` alone would write for minutes first. The kill pages "ithildin-shipper.service failed and restarts", which is expected, unless the shipper paged a restart within the hour.
3. Tell the owner the unit, boot id and `cursor` of each line that may carry the credential, in every unit that may have written it, never its text, so the credential reaches no chat, ticket or shell history. The owner runs step 4 for each such line. Step 5 restarts the shipper once, and the owner runs its search for each line's cursor. The stored event where a line was found carries all three, as its stream's name and its `cursor` field. On the VM, `sudo journalctl -u <unit> -o json --output-fields=_SYSTEMD_UNIT --since <time> --until <time>` around a line's time prints each entry's cursor and boot id with no message text.
4. The owner deletes each stream of that unit that may hold the credential. The owner lists them with `aws logs describe-log-streams --log-group-name /ithildin/<e>/host --log-stream-name-prefix <unit>/ --profile ithildin-<e>`, and deletes each with `aws logs delete-log-stream --log-group-name /ithildin/<e>/host --log-stream-name <unit>/<boot id> --profile ithildin-<e>`, which only the owner's role may do.
5. The fix teaches the withholding the leaked form, so the shipper withholds every copy it ships after it starts again, since it resumes from its saved place and ships each line since. Once the fix is on the VM, run `sudo rm /var/lib/ithildin/shipper.stop` and `sudo systemctl start ithildin-shipper.service`. Once the lag has caught up, the owner searches the unit's streams for any copy of the line that came back with `aws logs filter-log-events --log-group-name /ithildin/<e>/host --log-stream-name-prefix <unit>/ --filter-pattern '"<cursor>"' --query 'events[].logStreamName' --output text --profile ithildin-<e>`. It prints only stream names, never the line, and the owner deletes each stream it prints, withheld or not, because a copy can hold a withheld part beside a whole credential. It usually prints nothing, because the shipper's saved place lies past a line it had already shipped.

A new VM starts with no stop file, so repeat the steps there if its unit may write the credential before the fix. The host's own journal keeps the line until journald's size or age bound removes it, readable by root and the shipper's group only. [The log store's drills](halts-and-drills.md) list the drill of these steps.

#### Say who may clear a halt on the account

A person's journaled `clear` ends a halt on its own only where the account's hard caps blob says so. Everywhere else the `clear` also has to name a release blob that only the owner's role can write, as `infra/modules/bucket` refuses every other principal on test's, shadow's and paper's buckets, and on live's once [#11](https://github.com/l3a0/ithildin-runtime/issues/11) builds it from that module. The caps blob's top-level `release_needs_blob`, beside `format`, `account`, `limits`, `holding_causes` and, on paper and live, `broker_account`, says which. Only the JSON boolean `false` lets a `clear` alone end a halt. An absent field, or any other value, reads as set, so the owner's release blob is needed. [What releases a firing](halts-and-drills.md#how-a-sort-runs) gives the whole rule.

1. On shadow and paper, write `"release_needs_blob": false` into the caps blob, so the operator may clear as the charter allows. Write it with the caps blob's first write, which step 7 of [Set up the shadow environment](#set-up-the-shadow-environment) makes, or every clear there needs the owner's release blob.
2. On live, leave the field out, so only the owner ends a live halt, once [#11](https://github.com/l3a0/ithildin-runtime/issues/11) builds live's bucket from `infra/modules/bucket`, which refuses every other principal a write of the caps and the releases.
3. Read the field back after each write of the caps, with `aws s3 cp s3://<bucket>/accounts/<account>/caps.json -`, because a typo such as `"false"` in quotes reads as set and fails closed with nothing said.

#### Say which faults hold the account

A fault of a holding cause writes a halt in the account's halts folder, and every later decision halts on it until a person clears it. The caps blob's top-level `holding_causes`, beside `release_needs_blob`, lists the causes that hold. A set that is absent or cannot be read, or caps whose `release_needs_blob` reads as set, hold every cause. [Rule 7: a halt is final for its decision](design.md#rule-7-a-halt-is-final-for-its-decision) gives the rule.

1. On shadow and paper, write the six words in the same write as `release_needs_blob`, at the caps blob's first write:

   ```json
   "holding_causes": ["unmatched_order", "snapshot_unstored", "price_kind_unstated", "quote_fault", "book_differs", "loss_unread"]
   ```

   Paper adds a seventh word, `account_settings`, in the write that pins its broker account's settings, as [Pin the broker account's settings](#pin-the-broker-accounts-settings) says.

2. On live, leave it out, so every cause that writes a hold holds there.
3. Read it back with the same `aws s3 cp` as above, and run the check in step 7 of [Set up the shadow environment](#set-up-the-shadow-environment) on it, which compares the list with the six words. Once paper's caps pin its broker account, run the check in step 4 of [Pin the broker account's settings](#pin-the-broker-accounts-settings) instead, which expects the six and `account_settings`. A list that holds anything but cause words, such as a word with a `-` in it, reads as every cause holding, which fails closed and holds on more than the drafts mean to. A misspelt cause word is kept and holds nothing, so the cause it meant does not hold, which fails open.
4. Narrowing the set later frees no halt already written. Clear each one with `ithildin halt clear`.

Two more cause words, `broker_breaker` and `store_breaker`, are the holds of execution's two breakers, which `execution/breaker.py`'s `CAUSES` names. The drafts leave both out. Each holds wherever `holding_causes` lists it, and on live, whose caps set `release_needs_blob`, at the first decision a breaker refuses. Past a breaker's count of 2 releases a session, where its releases cannot be read, or where a release the journal holds breaks the count, the hold applies whatever the list says. [How a breaker closes and its halt releases](design.md#timeouts-and-breakers-how-a-breaker-closes-and-its-halt-releases) gives the rule.

#### Pin the broker account's settings

A stolen broker key can move value out of the account by a withdrawal. So recover, at every decision, and the read after the close, once a session, compare the account's settings with what the caps blob pins, and halt on any difference, as [The session account check](design.md#the-session-account-check) says. The pins sit in the caps blob's top-level `broker_account` section, beside `limits`, and the platform never writes them. A paper or live account whose caps hold no section halts every decision, and so does shadow's where its caps hold one, since the simulated broker holds no configuration.

1. **Read the values where the key already lives.** Read paper's from Alpaca's paper console, never with the key copied into a session or a file. Note the crypto status the console shows and each setting of the account's configuration with its value.
2. **Write the section**, in the same write as the rest of the caps blob, as [Set it up, before the merge that adds it](#set-it-up-before-the-merge-that-adds-it-1) writes shadow's. `crypto_status` lists every status the account may report, and `configuration` holds every setting the broker answers, each with its value as the broker answers it, such as `true`, `"1"` or `0`. A setting the broker answers and the section leaves out is a difference, and so is one the section pins and the broker leaves out.

   ```json
   "broker_account": {
     "crypto_status": ["<the status the console shows>"],
     "configuration": {"<setting>": <its value>, "...": "..."}
   }
   ```

3. **Add `account_settings` to `holding_causes`** in the same write, where the caps write the set. Caps that need no release blob and leave it out hold nothing on a difference.
4. **Check the copy read back**, with `uv run python -c 'import sys; from ithildinruntime.core.holding import ACCOUNT_SETTINGS, CAUSES; from ithildinruntime.core.limits import parse_account_pins, parse_holding_causes as causes; d = open(sys.argv[1], "rb").read(); print(parse_account_pins(d, sys.argv[2]) is not None, causes(d, sys.argv[2]) == frozenset(CAUSES) | {ACCOUNT_SETTINGS})' <copy> <account>`, expecting `True True`. A section of another shape prints why and names no value. `False` in place of the second word means the holding causes are not exactly the six and `account_settings`.

The halt names each setting that differs by name, and the key of the stored `settings.json` that holds the broker's values. A setting the caps do not pin whose name is not one Alpaca documents, and a whitelist entry whose id is not a UUID, are named by their place instead, a setting among the answer's names in sorted order and an entry in the answer's order. A name the section pins is shown as written, so pin a name Alpaca does not document only after checking it holds no account number and no address. Only execution's and monitoring's roles may read that key, so read it with the owner's credential, in these steps, which print only what each bullet below needs.

1. **Copy it to the laptop's private folder**, readable by its owner alone, with `(umask 077 && aws s3 cp s3://ithildin-runtime-<environment>/<key> ~/.config/ithildin-runtime/settings.json)`, whose parentheses keep the private mode to that one command, where `<key>` is the one the halt or the alarm's reason names. Its second `received` entry, where the whitelist was read, is the whitelist's page as the broker answered it, which holds each whitelisted address, so never print the whole file, and no part of it goes into an issue, a pull request or a chat. The one value a bullet writes goes into the caps section alone.
2. **List the setting names in sorted order**, which is the order a place counts in, with `jq -c '.body.entries[0].configuration | keys' ~/.config/ithildin-runtime/settings.json`.
3. **List the whitelist's entry ids**, in the answer's order, with `jq -c '.body.entries[0].whitelist | if type == "array" then map(if test("^[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$") then . else "not shown" end) else . end' ~/.config/ithildin-runtime/settings.json`. An id that is not a UUID may be an address, so it shows as `not shown`, as the halt hides it, and a whitelist that is not a list prints as it is stored, such as `null`. `null` beside one `received` entry, as `jq '.body.entries[0].received | length'` counts them, means the whitelist was not read. Any entry at all sends the reader to the bullet on a stolen key.
4. **Print one setting's value** as the broker answers it, ready to write into the section, with `jq -c '.body.entries[0].received[0].body.data | fromjson | .["<setting>"]' ~/.config/ithildin-runtime/settings.json`. The `configuration` map holds the platform's text of a value, so a value copied from it fails its pin again.
5. **Delete the copy** with `rm ~/.config/ithildin-runtime/settings.json` as soon as the step that needs it has printed, before the bullet's other steps, such as rotating a key.

- **A setting differs, is not pinned, or is missing.** Where the owner changed the account on purpose, write the new value into the section, as step 4 above prints it, then clear the hold with `ithildin halt clear`. A pinned setting whose value differs and that nobody changed on purpose goes to the next bullet, because the platform never writes the account's settings, so that change came through the key. A setting that is not pinned or is missing can also come from Alpaca changing its answer, so check Alpaca's changelog first, and follow the next bullet where it shows no such change. Where it shows one, check the new setting's value against the console or Alpaca's documented default before pinning it, because a stolen key may already have set it, and follow the next bullet where they differ.
- **The crypto status is outside the pinned set, or the whitelist holds an entry.** Treat it as a stolen key until shown otherwise. Pull the kill switch, rotate the broker key as [Give paper its broker key and open its account](#give-paper-its-broker-key-and-open-its-account) gives it, remove the entry at the broker's console, and change each setting that differs back to its pin there. Clear the hold only once the key is rotated and the next read matches every pin.
- **The settings changed between two attempts at one decision.** The halt names the key of the first stored read, and the alarm's reason names the later read, stored beside it as `settings.attempt-<n>.json`. The halt names both where the later read adds a difference from the pins, or where the caps that judged the first read were already stored. Read both, each by the steps above. Where either holds a whitelist entry or a crypto status outside the pinned set, or a setting that moved without the owner changing it on purpose, follow the bullet above on a stolen key, whatever the console shows now, because a key that changed a setting and changed it back has still acted. Otherwise read the account's configuration and whitelist in the broker's console now, and check each against the section's pins. Where both match every pin, clear the hold with `ithildin halt clear`. Where either differs, follow the bullet above for the kind of difference it is. A setting the console does not show is judged again at the next recover.
- **The broker answered no configuration, or a whitelist that is not a list.** Treat it as a difference. The decision halts and recover holds the account, so read the stored read by the steps above before clearing the hold.
- **The settings or the whitelist read was refused, or its page was not JSON.** The read is what failed, so the decision halts and holds nothing. The halt ends with `ConfigurationRefused` or `WhitelistRefused`, which says which request Alpaca refused. On paper, a `WhitelistRefused` is answered by [Leave paper's whitelist unread](#leave-papers-whitelist-unread). On live it halts until Alpaca answers the request. A `ConfigurationRefused` has no setting that skips it, so it goes to the owner on an issue. Any other ending, such as `Unreadable`, `RateLimited` or `ServerFailed`, means the read failed rather than was refused, so read the next decision, and take it to an issue where it repeats.
- **The caps' `broker_account` section cannot be read.** The halt names the field at fault. The decision halts and holds nothing, so correct the section as steps 2 to 4 above write it, and the next decision reads it.
- **The caps were rewritten while two instances ran one decision.** The halt says `caps.json` came from another caps blob than the one the attempt judged by, and recover holds the account. It names neither read of the settings. The first is `settings.json` beside that `caps.json`, and a later one, `settings.attempt-<n>.json`, is there only where the two differed. Read each that is there, then follow the bullet on settings that changed between two attempts, which says when the hold may be cleared.
- **The whitelist was not read.** The stored read has no whitelist, and the caps now say it is read. The caps changed between two attempts at one decision, so read them back with `aws s3 cp`, then clear the hold.

##### Leave paper's whitelist unread

Alpaca refuses one of the check's two requests on paper, and every decision halts on it. Paper's account holds no money to withdraw, so paper's caps may say that its whitelist of withdrawal addresses is not read. Paper then proves nothing about the whitelist, as [The session account check](design.md#the-session-account-check) says. Live ignores the field and always reads the whitelist.

Write the field at any time, a session included. A release from before the field ignores it and halts as it did, so the write takes effect at the next decision of a release that reads it, and a rollback needs no change to the caps. Paper rolled back to such a release halts at every decision while Alpaca refuses the request.

1. **Make the new caps**, in a checkout of `main`. It prints `False` where the new file leaves the whitelist unread, and an error where a part of it failed.

   ```bash
   (umask 077 && aws s3 cp --profile ithildin-paper --region us-east-1 s3://ithildin-runtime-paper/accounts/paper1/caps.json ~/.config/ithildin-runtime/caps-paper1.json && jq '.whitelist_read = false' ~/.config/ithildin-runtime/caps-paper1.json > ~/.config/ithildin-runtime/caps-paper1-new.json) && uv run python -c 'import sys; from pathlib import Path; from ithildinruntime.core.limits import parse_account_pins, parse_caps, parse_whitelist_read; d = Path(sys.argv[1]).expanduser().read_bytes(); parse_caps(d, "paper1"); parse_account_pins(d, "paper1"); print(parse_whitelist_read(d, "paper1"))' ~/.config/ithildin-runtime/caps-paper1-new.json
   ```

2. **Write them**, only where step 1 printed `False`, and read them back. `cmp` prints nothing where the copy matches. Where either command fails or `cmp` prints anything, run both again. Where it still does, put the first copy back with the same `put-object` and `--body ~/.config/ithildin-runtime/caps-paper1.json`, and read back with `cmp - ~/.config/ithildin-runtime/caps-paper1.json`. Once that matches, the field is not written, so do step 3 and start again at step 1 another time.

   ```bash
   aws s3api put-object --profile ithildin-paper --region us-east-1 --bucket ithildin-runtime-paper --key accounts/paper1/caps.json --body ~/.config/ithildin-runtime/caps-paper1-new.json
   aws s3 cp --profile ithildin-paper --region us-east-1 s3://ithildin-runtime-paper/accounts/paper1/caps.json - | cmp - ~/.config/ithildin-runtime/caps-paper1-new.json
   ```

3. **Delete both copies** once either read back matches, or where step 1 stopped and nothing was written, with `rm -f ~/.config/ithildin-runtime/caps-paper1.json ~/.config/ithildin-runtime/caps-paper1-new.json`.
4. **Read the first decision of the next session** with `uv run --locked --extra ithildin ithildin status --account paper1`, after 10:00 New York time, at the `execution/recover` line of that day's run. No such line proves nothing yet. What its halt says decides the next step.
   - No halt means the whitelist was the request Alpaca refused.
   - A halt that says `the broker's settings failed with Refused` comes from a release from before the field, so read the next session's.
   - A halt that ends with `ConfigurationRefused` means Alpaca refuses the other request, which no field skips, so it goes to the owner on an issue.
   - A halt that ends with `WhitelistRefused` means the field did not take effect, so read the caps back.
   - Any other halt is another cause, which [Halts and drills](halts-and-drills.md) lists.

#### When an order or fill the platform did not send pulls the switch

Each order or fill the journal keeps as unmatched also pulls the account's kill switch, under the name `outside-<n>`, where `n` is the entry's number. Execution creates `switch.json` only where none stands, and never writes over one, so a person's own pull is never dropped. Its pass then cancels what rests at the broker before the auction, as [`ithildin switch pull`](#ithildin-switch-pull---account-a---name-n) describes for a person's pull.

1. Read the entry with `ithildin halt explain`, and the broker's order or fill at its console.
2. First see in `ithildin status --account <a>` that an entry of the kill switch stands, and where none does, make the pull by hand as step 5 says. Until the switch stands, the entry's own hold is all that stops an order, and this step ends that hold. Then, for a fill, bring it into a strategy's book before any clear, with [`ithildin fill confirm`](#ithildin-fill-confirm---account-a---entries-n---strategy-s---source-brokerother---reason-why). Never run `ithildin halt clear` on a fill first, unless it is for zero shares. That clear moves no book, so the next decision finds a book without the fill, halts and leaves one more hold. A fill someone has cleared already is still brought in with the same command. Then work down what the command lists, in its order and under the conditions it prints, up to the kill switch's entries.

   The command takes no order that has not filled and no fill for zero shares. For one of these, do the same by hand, in this order.
   1. Clear the entry's own hold with `ithildin halt clear`, an order's only once the broker no longer lists it as open.
   2. Clear each hold that `ithildin halt explain` lists from a decision that halted since, a `loss_unread` hold only as [What to do about a hold on a day's loss that could not be read](#what-to-do-about-a-hold-on-a-days-loss-that-could-not-be-read) says. Clear a hold with another cause only once that cause has ended.
   3. See that the `stage execution/recover` line of `ithildin status` names a decision later than those clears and says `succeeded`.
3. Once the four things below hold, and not before, clear the switch's entry with `ithildin switch clear --account <a> --name outside-<n> --reason <why>`. The four things are these.
   1. The cause is understood.
   2. The account matches the book.
   3. Execution's cancels for the pull are done, because once the switch is deleted execution cancels nothing more, and what still rests stays working.
   4. For a pull made during a session, the send of each decision already due has ended. A send is the step that submits a decision's orders to the broker, and one still running goes on once both are clear, so it can submit a pair's second leg alone.

   The second rule of [Every kill switch pull in these steps](#every-kill-switch-pull-in-these-steps) says how to tell that the last two hold, and what to do where they do not. Where execution made the pull, no command printed a line about its cancels. So pull again with `ithildin switch pull --account <a> --name outside-<n>` in a session that is open and not yet at its [cancel cutoff](architecture/06-runtime.md#the-cancel-cutoff), and go by that pull's line. Once a person clears the pull, execution never makes it again.

   A trade kept as several entries owes a pull for each, and execution makes the next one only once no switch stands. So repeat this step for each `outside-<n>` that follows. For a fill, then switch the strategy on with [`ithildin strategy on`](#ithildin-strategy-on---account-a---strategy-s---reason-why), last of all. After a trade of the broker's own, wait until the strategy holds nothing, because each decision closes what is left and a switch-on ends that. Where it was off before the confirmation, leave it off until the reason it was switched off has ended.
4. Where a switch already stood when the entry was kept, the pull stays owed, and the first read after that switch is cleared creates it. Execution that came up halted, or whose strategy files do not load, reads only once at its start, so there step 5 applies once the other switch is cleared. So clear the other cause first only where the outside order is understood too and the last two of step 3's conditions hold for the other cause's pull.
5. Run `ithildin status --account <a>`. Where no `kill switch entry outside-<n>` line stands, the pull did not land, so pull it by hand with `ithildin switch pull --account <a> --name outside-<n>`. The alarm's reason gives the same command, and a halt that `status` prints may give it too. Where `status` says the journal could not be read, so no entry's number shows, pull it by hand under `outside-unread` with `ithildin switch pull --account <a> --name outside-unread`. Once the journal reads, run that same command again, which journals the pull, then pull each `outside-<n>` that `status` lists by hand, as above, before clearing `outside-unread`, because no read of execution's makes those pulls while a switch stands. That clear waits for the last two of step 3's conditions too.
6. Where the reason says an unmatched order or fill may have landed as entry `<n>` with its answer lost, it pages under `outside-<n>`, beside the store's own outage. Read entry `<n>` with `ithildin halt explain` once the journal answers, and run `ithildin status`. Where entry `<n>` is an unmatched order or fill of any writer and `ithildin status` prints no `kill switch entry outside-<n>` line, pull it by hand with the command the reason gives. Where the journal still does not answer, pull it anyway, since a needless pull stops the account and cancels its resting orders and harms nothing else, and clear it once entry `<n>` shows otherwise and the last two of step 3's conditions hold. A pull made while the journal is down leaves its own entry unwritten, so run the same `ithildin switch pull` command again once the journal answers, which journals it. Execution does not pull a name that already stands.
7. Where the reason says the switch stands under `outside-<n>` but its pull may not be journaled, the account is stopped already and needs no pull by hand. The next read journals the pull from the switch's body.

#### End a fill in dispute

A fill is in dispute where the broker sent one fill id twice with two contents: another order, instrument, number of shares, price or time. The book keeps the first content, and every decision halts until a person ends the dispute, because the record does not say which content is true. A dispute pulls no kill switch.

1. Run `ithildin halt explain --account <a> <n>`, where `n` is the number the halt's reason gives for the second content. It shows both contents, with the number of the entry that holds each.
2. Look up the fill at the broker's console, and compare its order, instrument, shares, price and time there with the two contents. On shadow the simulated broker has no console, so tell the owner and leave the dispute standing until the owner rules.
3. Where the broker's record shows the first content, run `ithildin halt clear --account <a> <n> --reason <why>`. On a live account only the owner can end a dispute, because live's hard caps ask for the owner's release blob.
4. Where the broker's record shows the second content, or neither, leave the dispute standing and tell the owner. A clear moves no book, so the next recover would halt on a difference in position or cash, until `ithildin override`, which [#11](https://github.com/l3a0/ithildin-runtime/issues/11) builds, corrects the book. A second content that differs only in the fill's time or its order moves no position and no cash, so recover may not catch a clear made by mistake.
5. Clear each hold that `ithildin halt explain --account <a>` lists from a decision that halted since, a `loss_unread` hold only as [What to do about a hold on a day's loss that could not be read](#what-to-do-about-a-hold-on-a-days-loss-that-could-not-be-read) says. Clear a hold with another cause only once that cause has ended.
6. See that the `stage execution/recover` line of `ithildin status --account <a>` names a decision later than the clear and says `succeeded`.

The broker's repeats of either content then change nothing. A third content is a new dispute, with an entry and a clear of its own. Where a clear releases nothing, such as one with no release blob where the hard caps ask for one, the halt's reason says why.

A release from before [PR #896](https://github.com/l3a0/ithildin-runtime/pull/896) reads the clear and does not count it for a dispute. So the account stays halted while such a release runs, whatever `ithildin halt clear` said. [What no rollback may go past](#what-no-rollback-may-go-past) bars going back to one once a journal holds a dispute. Step 5 clears the holds its halted decisions leave.

On paper neither a dispute nor a hold keeps a new release back. So where these steps need a newer release, clear nothing to make way for it. [Bring a fix to a stopped paper account](#bring-a-fix-to-a-stopped-paper-account) gives the steps, and the account stays halted meanwhile.

### Measure a stress move

The risk gate's net cap follows the stress move, m, and every order halts until the hard caps name a record of it. [How the stress move is measured](architecture/05-building-blocks.md#how-the-stress-move-is-measured) says what the command reads and why, and [The stress move's record](architecture/08-crosscutting-concepts.md#the-stress-moves-record) what each key holds.

#### Run the command

It reads a folder that holds a copy of marketlake's lake, so it needs no credential, and it writes nothing but what it prints.

```bash
uv run python -m ithildinruntime.runtime.stress_move --lake <folder> --strategy <name> --through <YYYY-MM-DD> --seam <YYYY-MM-DD>
```

1. `--through` is the last session, and `--seam` a session a new series starts on, given once for each in order. Each leg's start comes from the strategy's own file, and no option changes it.
2. A run takes minutes, and longer the more partitions the lake lists.
3. A run that refuses prints one line to stderr, nothing to stdout, and exits nonzero. The line names the lake's folder, the mirror's and the checkout's by a word for each.
4. A comment line above the record names each record of the strategy that is larger, or whose move this run did not count. Read why before committing the new one.

#### Commit a record

1. Append what the command printed to `src/ithildinruntime/core/stress_moves.toml`. A record names its strategy, so for a private one first ask the owner where it goes, as [Keep a private strategy's sample out of public pages](#keep-a-private-strategys-sample-out-of-public-pages) says. Never change or remove a record that is there, apart from [withdrawing one](#withdraw-a-record).
2. Fill in each flag's empty `what`, which says what the flagged price was. The reader refuses a record with one empty.
3. Where the record's `series` hold captured bars, check that its `splits` names the SHA-256 of `src/ithildinruntime/data/splits.csv` at the commit you merge into, and that its `split_rows` are that file's split rows for its instruments. The command refuses a pair of captured bars that no covered row holds, so a record over them needs [a covered row](#write-a-row-of-the-record-of-splits) reaching its `through` first. While none does, the older record's age keeps running.
4. Read each move under `left_out`, which m does not count. Where a source holds both its sides, compare it with m.
5. A move at step 4 that is at or above m, or that no source measures, stops the commit and goes to the owner.
6. Pin the record in `tests/test_stress.py`'s `PINNED`, by hand.

#### Raise the stress move

A larger record binds as soon as the release that carries it runs, whatever the caps hold. It stops binding if that release is rolled back or the record is withdrawn, and the net cap then grows with nothing halted. So the owner takes three steps, the first two before the release that carries the record runs.

1. Compare the dollars of each held leg with the net cap the new m gives. Where one is over it, the gate can refuse an exit of the pair once m is raised, and where each is, both, until the target, a cap, V or the prices move. Once the gate refuses such an exit, on shadow and paper the owner waits for one of those to move, with no trade by hand, as entry 1 of [2026-12-15](design.md#2026-12-15) says. On live nobody trades the position by hand either, and the act is a person's closing order sent through the risk gate, which [#738](https://github.com/l3a0/ithildin-runtime/issues/738) builds before the Live step. [#738](https://github.com/l3a0/ithildin-runtime/issues/738) also settles whether the gate refuses that order as it refuses the strategy's exit.
2. Write the caps' `stress_move` up to the new record's, or keep it at a floor the caps hold where that is higher, as [Write the caps of a strategy that holds a fund on the S&P 500 or the Nasdaq-100](#write-the-caps-of-a-strategy-that-holds-a-fund-on-the-sp-500-or-the-nasdaq-100) says, leaving `stress_vintage` and `stress_through` on the older record. Raise `stress_high` in the same write where the new m is above it, because the caps halt every order otherwise. A rollback then loses nothing.
3. Move `stress_vintage` and `stress_through` to the new record only once the release that carries it would not be rolled back. A release rolled back past the record the caps name halts every order, so before such a rollback move both fields back. Move to the new record before the older one's age passes, whether it is larger or not. For one that is no larger, this step alone is enough.

#### Write the caps of a strategy that holds a fund on the S&P 500 or the Nasdaq-100

Every exchange-traded fund on the S&P 500 or the Nasdaq-100 started after 1987, SPY first in 1993 and QQQ in 1999, so its record leaves out that index's fall of October 1987, which the caps cover by hand. design.md's `**Why the caps of funds on the S&P 500 and the Nasdaq-100 reach back to 1987.**`, under [Strategies, schedules and decisions](design.md#strategies-schedules-and-decisions), gives the reasoning and the formula.

**Table:** The 1987 floor of a leg, by the index it tracks and the multiple of that index's daily return it holds, negative for a fund that moves against it

| Index | Multiple | Funds such as | Floor |
| --- | --- | --- | --- |
| S&P 500 | 1 | SPY, IVV, VOO | 0.24570586 |
| S&P 500 | 2 | SSO | 0.47029111 |
| S&P 500 | 3 | UPRO, SPXL | 0.67375578 |
| S&P 500 | −1 | SH | 0.26682645 |
| S&P 500 | −2 | SDS | 0.55477349 |
| S&P 500 | −3 | SPXU, SPXS | 0.86384112 |
| Nasdaq-100 | 1 | QQQ, QQQM | 0.21455657 |
| Nasdaq-100 | 2 | QLD | 0.40646524 |
| Nasdaq-100 | 3 | TQQQ | 0.57572600 |
| Nasdaq-100 | −1 | PSQ | 0.23720447 |
| Nasdaq-100 | −2 | QID | 0.49705683 |
| Nasdaq-100 | −3 | SQQQ | 0.77955710 |

These floors are exploratory. Each floor at a multiple other than one is the move of an ideal fund that resets daily at the index's close, and none of the funds named at those multiples traded in 1987.

1. Find each leg's floor in the table. A leg that tracks neither index has no floor. A multiple from one to three times in either direction that the table leaves out takes design.md's formula, and a fund that moves against its index takes the formula's absolute value. Stop where a leg holds less than one or more than three times its index in either direction, or where two legs hold one index at different multiples, because such caps are not written until the owner rules on that strategy.
2. Take the strategy's floor as the largest of its legs' floors. So a strategy with SPY and QQQ legs takes SPY's, 0.24570586.
3. Write the caps' `stress_move` as the larger of the floor and the largest m of the strategy's records, and `stress_vintage` and `stress_through` on its record as usual.
4. Write `stress_low` as the floor in the same write, so a later write of `stress_move` below the floor halts every order rather than loosening the cap with nothing said.
5. Write `stress_high` at or above that `stress_move` in the same write, because the caps halt every order otherwise.
6. Keep `stress_move` at or above the floor at every later write, at the second step of [Raise the stress move](#raise-the-stress-move) and in [Withdraw a record](#withdraw-a-record).
7. Read `stress_move` and `stress_low` back against the floor with the other fields, because no record holds it.

#### Withdraw a record

A withdrawal ends what the record held, so the net cap can grow with nothing halted, and caps that name the record halt every order once the release runs. So before the change merges, the owner writes `stress_move` to what should stand, never below a floor the caps hold, and moves the caps to another record the running release already carries where they name this one. Where there is no other, a release that carries a new measurement runs first, and the withdrawal comes in a later one. The change adds `withdrawn` with the reason, does the same in `PINNED`, and says which `stress_move`, `stress_vintage` and `stress_through` the owner's caps hold. A record of the same strategy and vintage is refused even beside a withdrawn one, so a right one is measured through another session.

### Write a row of the record of splits

`src/ithildinruntime/data/splits.csv` records every split of every instrument the platform reads, and the spans of sessions over which it holds every split. Every decision halts on a split it does not hold, apart from the three kinds the design doc's rule names as still reading as a move, and on a pair of sessions no covered row and no quote covers, so a person writes a row before a split's first session and when the covered rows fall behind. The design doc's rule that [a split reads as neither a gain nor a loss](design.md#a-backtest-names-what-it-could-not-have-traded-and-each-model-states-how-it-fails) says why. Rows are only ever added, by a pull request the owner merges, and `tests/test_data_files.py` pins each by hand. Where only a private strategy needs a row, or a saved answer behind it, first ask the owner where it goes, as [Keep a private strategy's sample out of public pages](#keep-a-private-strategys-sample-out-of-public-pages) says. Once the owner has answered, the rows of an instrument that only a [strategy bundle](design.md#where-a-strategy-comes-from) names go in the bundle's own `reference/splits.csv`, never here, and a new bundle answers a halt that asks for one.

#### Fetch and save what a row is read from

An answer a row is read from is recorded data. An issuer's filing can be fetched again, while a vendor's answer of that day cannot. So `runtime.save_answer` keeps two things true for every saved answer.

1. A saved answer and its entry are never replaced or deleted. The saved file is written only where no file of its key exists, and then locked with `chflags uchg`, which the same user can clear, so the lock guards against a mistake only. The copy and the entry's copy are written with S3's create-only write. The listing only grows, and `tests/test_data_files.py` pins each entry.
2. A copy off the machine, checked against the answer's SHA-256, exists before any row can cite the answer as `sha256 <64 lowercase hex digits>`. The command adds an entry only once the copy's SHA-256, read back from S3, matches. The loader halts every decision on a row that cites a SHA-256 the listing does not hold.

The command and steps 3 to 5 write the public listing, `src/ithildinruntime/data/split_answers.csv`, whose addresses name the instrument. So none of this is for an instrument that only a [strategy bundle](design.md#where-a-strategy-comes-from) names. Its answers are listed in the bundle's own `reference/split_answers.csv`, and no command writes that file yet.

The steps, in order.

1. Fetch each answer for the record of splits into a file outside the repository, whether or not a row will cite it. Keep an issuer's filing as fetched and a vendor's answer as its connector returned it. The command never fetches.
2. Save each file from a checkout on a branch, on the owner's Mac, because only macOS has `chflags`. Sign in first with `aws login` under the owner's profile for marketlake's AWS account, and set `AWS_PROFILE` to it, because the copy goes to marketlake's bucket under that login.

   ```bash
   uv run --locked --extra save-answer python -m ithildinruntime.runtime.save_answer --file <path> --address '<where it came from>' --fetched-from <YYYY-MM-DDTHH:MM:SSZ> --bucket <marketlake's backup bucket>
   ```

   - `--address` names the address fetched, or the call a connector made and its parameters, and keeps any comma. The listing is public, so the command refuses an address carrying a key, a token, a password or a path on the machine, in the forms its check names. It catches no other form, so read the address before saving it. It also refuses some addresses that hold none, such as one with a page token, or one that starts with `/`, and then the call is named without that word, or the vendor's path is written after the vendor's name.
   - `--fetched-from` is the UTC instant the fetch started, to the second or to the minute. `--fetched-to` gives where a fetch that spans a time ended, and is the start where left out.
   - `--name` gives the file a name other than its own. A name is letters, digits, dots, dashes and underscores, starting with no dot.
   - `--bucket` is marketlake's backup bucket, the one that already holds `ithildin-runtime/splits/2026-11-27/`. marketlake's own `infra/bootstrap` names it in its `backup_bucket` variable.
   - `--extra save-answer` adds `botocore[crt]`, which botocore needs to read a login made with `aws login`, and `--locked` runs the version `uv.lock` pins.

   It saves the file under `~/.config/ithildin-runtime/splits/<date>/<name>`, where `<date>` is the UTC date the fetch started, and locks it. It copies the file under `ithildin-runtime/splits/<date>/<name>` of the backup bucket, until [#11](https://github.com/l3a0/ithildin-runtime/issues/11) gives saved published texts a prefix the [replication rule](design.md#rule-1-the-replica-before-live) copies. It writes the entry beside the copy as `<name>.entry.csv`, so the address and fetch time leave the machine before the branch that lists them merges. Last, it adds the entry to `src/ithildinruntime/data/split_answers.csv`. It prints where botocore found its credential, such as `login`, where each copy went as `s3://<bucket>/<key>`, and the file's SHA-256. One run at a time holds a lock on the folder, and a second run started meanwhile refuses before it writes anything. A run also refuses where the listing changed while it ran, and running it again goes on from the copies. That check runs just before the listing is replaced and cannot see a change in the instant between, so pull nothing into the checkout and edit nothing there while the command runs.
3. Cite every answer a row is read from in its `read_from` as `sha256 <64 lowercase hex digits>`, beside the address and fetch time, because the loader checks only that form against the listing. `src/ithildinruntime/data/splits.py`'s docstring lists the other forms the loader halts on, such as a commit hash in a link, and those it does not catch, such as a file name alone. `read_from` holds no comma, because the loader splits the row on commas. It is public too, so it holds no key, token or password, and it is read before it is committed.
4. Add each new entry, as the listing holds it, to `ANSWER_ROWS` in `tests/test_data_files.py`, which pins every entry, or the pull request's checks fail.
5. Commit the listing's new entries on the branch, those no row cites included, and open a pull request.

A run that stops partway, such as on a refused or unanswered call to S3, is finished by running the same command again. It goes on past each step already done, and locks a saved file it finds unlocked. Where a saved file, a copy or an entry already holds something else, it refuses, naming the key, and never writes over it. Two cases get past that refusal.

1. A run that stopped after the entry's copy, rerun with a value typed differently, meets `<key>.entry.csv` holding the first run's values. Read that file in the bucket and run again with exactly its values.
2. Where the saved file or the copy holds other bytes, save this file under another `--name`, and a person decides which answer a row cites.

The price of the two guarantees is three things.

1. The lock guards against a mistake only, because the same user clears `chflags uchg` with no privilege.
2. Each entry the command writes is held twice, in the listing and beside its copy, so the two can differ until a check compares them. The ten entries of 2026-11-27, saved by hand, have no entry file. That date's copied `README.md` gives the address and fetch time of nine of them and no SHA-256.
3. Saving an answer takes the owner's Mac and the owner's AWS login, and a fault in the listing halts every decision, as a fault in the record does. That login is the root user of marketlake's account, so a mistake made while signed in can reach the whole account, not only `ithildin-runtime/splits/`, until [#11](https://github.com/l3a0/ithildin-runtime/issues/11) gives the runtime its own prefix and a narrow role that may copy only under it ([2026-12-01](design.md#2026-12-01)).

The folder of 2026-11-27 was saved and copied by hand before the command existed. Nine of its files are listed with the addresses and times its locked `README.md` gives, at the minute where that is all it gives, and `README.md` itself, which was not fetched, with its modification time. Its copy was checked against each SHA-256 with `S3Store.head`. Nothing reads the copy back on a schedule. That read-back is [#11](https://github.com/l3a0/ithildin-runtime/issues/11)'s restore drill, and the listing holds each answer's expected SHA-256 for it. Nothing deploys yet, so the first reads that rely on a row are a stress run or a backtest run by hand, and then the first shadow decision, once [#202](https://github.com/l3a0/ithildin-runtime/issues/202) deploys on merge. A connector's rendering of a vendor's answer is what is kept, so a connector that drops a row or a page also goes unseen in the saved file.

#### Write a split row

1. Read the issuer's filing on SEC EDGAR that announces the split, and its index page, which gives the time EDGAR accepted it.
2. Read Alpha Vantage's `SPLITS` and Massive's `GET /stocks/v1/splits` for the ticker on the same day.
3. Write the row only where all three agree on the ratio and the first session on the new scale. Where they disagree, write nothing and take the question to the owner.
4. Write `new_shares` and `old_shares` as whole numbers, such as 1 and 8 for a one-for-eight reverse split, and `known_at` as the UTC instant the filing became public. Where EDGAR accepted it before a session's open, write that open, as USO's row does for 2020-04-22.
5. Merge it before the split's first session. From `known_at` the gate refuses an order that adds on the instrument, and from the first session every decision that reads bars of it not already adjusted for it halts until [#190](https://github.com/l3a0/ithildin-runtime/issues/190) and [#191](https://github.com/l3a0/ithildin-runtime/issues/191) land.

#### Write a covered row

1. Read both vendor lists for the instrument on one day, and write that day as the row's `added`, since the loader measures the 5 sessions from it.
2. Where neither lists a split in the span other than the record's own rows, write a covered row from the span's first session to a last session at least 5 sessions before that day. A list that cannot be read stops the row.
3. Start an instrument's first covered row on its first raw bar, or on the last session of Schwab's import before it, never earlier and never later. A list shows no split only inside the span it reaches, and a split before the first covered row reads as one the platform held no captured bar across, so a later start would let a split's halt end while a book or a cap written before it is on the old scale. `tests/test_data_files.py` pins each instrument's start.

A halt that says the record of splits does not reach a pair of sessions is released by a covered row reaching the later one. A halt on a step of 30 percent down or 42.9 percent up is released by a split row, or by a covered row once both lists show the move was real. On the decision's own session no covered row can reach the pair yet, so a halt there that waits on one stays for that session.

#### Withdraw or correct a row

1. A wrong ratio is a new `split` row on the same instrument and first session, added on a later date.
2. A wrong date is a `withdrawn` row on the old key and a `split` row on the new one.
3. A false split is a `withdrawn` row, added on a later date than the split row it ends, whose `read_from` says why the row was wrong.

A release that changes the file while a Paper sample is open owes the sample a replay that reads the new file, as [any platform change does](design.md#a-strategy-is-judged-over-a-sample-and-runs-unchanged-through-it).

### Hold out a window, and load one

A strategy tested on prices an earlier study already used can look better than it is. So a span of prices held back from research is written down before the first search that could load it, and each load of it is recorded before any price is handed over. The design doc's rule that [a held-out window is spent once it is loaded](design.md#a-backtest-is-judged-against-its-position-bias-and-a-significance-test-is-built-where-its-null-holds) says why.

Two things hold this.

1. **The list**, `src/ithildinruntime/data/held_out.toml`. It holds each window, each read known to have been made before loads were recorded, and each load whose run has been reported. Entries are only ever added, by a pull request the owner merges, and `tests/test_data_files.py` pins each one. Where only a private strategy needs an entry, first ask the owner where it goes, as [Keep a private strategy's sample out of public pages](#keep-a-private-strategys-sample-out-of-public-pages) says.
2. **The records of loads**, one blob for each load, numbered from 1, under `ithildin-runtime/held-out/loads/` of marketlake's backup bucket. S3 refuses a second blob at a number, so the numbers give the order of two loads made at once.

#### See whether a span is spent

Run this before a search is written. It reads no price and writes nothing. Sign in first with `aws login` under the owner's profile for marketlake's AWS account, and set `AWS_PROFILE` to it.

```bash
uv run --locked --extra save-answer python -m ithildinruntime.runtime.held_out --bucket <marketlake's backup bucket> [--instruments <ticker>,<ticker> --first <YYYY-MM-DD> --last <YYYY-MM-DD> [--strategy <name>]]
```

1. It prints the windows, the listed reads and the stored loads. With a span, it also prints the label a load of that span would get. `--strategy` keeps the label to that strategy's settings, and the label then names each other strategy whose settings came from one of the reads.
2. A label that starts `in-sample` names each earlier load and listed read that shares an instrument and a session with the span, and each setting chosen or checked on one. A result there is never quoted as out-of-sample evidence.
3. A label that starts `no earlier read is recorded` says only that. A read nobody listed is unknown.
4. It reads the list as the checkout holds it, so update `main` first. It refuses an instrument the security master lacks and a strategy with no tracked file, because a mistyped name matches no read.
5. It refuses a bucket that lacks the newest saved split answer `data/split_answers.csv` lists, because an empty listing of the wrong bucket would read as no loads. A refusal is one line on stderr and a non-zero exit.
6. Sign out when it is done, with `aws logout --profile <the profile>`, because the sign-in is the account's root user.

#### Add a window

1. Add a `[[window]]` entry below the last one. Give it a name, its instruments, its first and last session, the date it is added, the source and SHA-256 of each instrument's bars, and a link to the ruling.
2. To change a window, add a new entry that names the old one in `supersedes`. Never edit or remove an entry, so dates once held out stay known as held out.
3. Add the entry's pin to `HELD_OUT_ROWS` in `tests/test_data_files.py`, or the pull request's checks fail.
4. Merge it before the first search that could load the window. The merge is the proof that it came first.

A read found later is a new `[[read]]` entry, added the same way. Write a bound nobody knows as `"unknown"`, which counts as overlapping.

#### Load a window

A run reaches a window only through `load` in `runtime.held_out_load`, and [the one test of chan_bollinger on later years](../research/chan_bollinger/later_years.md) is the first run that called it. Before a run:

1. Merge the written test, and every entry the list needs. The step compares both files with the ones GitHub's `main` holds at that moment.
2. Run from a clean checkout, with `gh` signed in, on a commit of `main` or of an open pull request. The record names that commit, and GitHub can drop one no branch or pull request holds.
3. Have a lake with a partition for each instrument and session of the span, which is marketlake's bucket itself or a folder that holds a copy of it, and a separate, empty folder for the files the step copies from it. Each try needs a new empty folder, because a refused one can leave files there.
4. Sign in to marketlake's AWS account as above.
5. Run the command above, which tries the login and the bucket before a load depends on them.
6. Name who runs it by GitHub login. That name, and the reason where there is one, stay in the record for good, so neither holds a path, a price or anything private.

A run decides from the first session the step names, the first whose lookback fits the span. It saves what its figures are computed from, with the load's key, because reading the prices again is another load. It reports no figure where the step says a read was refused, because the receive loop turns a refused read into one halted decision and goes on.

A second load by the same strategy and written test names the newest earlier one and the reason, whatever its span. The written test is told by its path or its bytes, so a repeat after a mend to it, or after a rename, still names the earlier load. It may be a repeat after a fault, or another span of the window, and the reason says which. It gets a record of its own, and the first one stays. Sign out as above once the loads are done.

#### Work the one test's figures out again

[The one test of chan_bollinger on later years](../research/chan_bollinger/later_years.md) was made on 2026-12-28, and [Entry 2](research-log.md#entry-2-the-one-test-of-chan_bollinger-on-2012-to-2026) of the research log holds its figures. It is not made again. `research.chan_bollinger.later`, the command that made it, refuses another load of the window while the bucket holds the result.

The run saved what its figures come from, so they can be checked, or worked out again after a mend, without another load. These steps read no price of the lake and leave the bucket as it is.

1. Make a clean checkout of commit `7e03b20e538adec413a34e4a38c16e359b8cbf2a`, which made the run. The strategy's file on `main` has changed since, so the command there refuses the saved run.
2. Sign in as above, and fetch the saved file into a new folder outside every git checkout. It holds the vendor's prices, so it goes in no repository, issue or pull request.

   ```bash
   aws s3api get-object --bucket <marketlake's backup bucket> --key ithildin-runtime/held-out/results/000001.json <new folder>/000001.json
   ```

3. Work the figures out. The command prints the file's SHA-256, which is `9946cc402e3e36f5933e9c110b81dc66ce5261f179bddc7aea90f1b4658193fd`, then the figures and their tables.

   ```bash
   uv run --locked --all-extras --all-groups python -m research.chan_bollinger.later --bucket <marketlake's backup bucket> --saved <new folder>/000001.json
   ```

   Where the SHA-256 differs, use none of the figures, change nothing in the bucket, and tell the owner. Where it matches, compare the figures with `main`'s copy of `research/chan_bollinger/later_figures.json`, which that older commit does not hold. Only `worked_out` may differ, which names the commit that worked them out. Where another figure differs, tell the owner.

4. Sign out with `aws logout --profile <the profile>`, and delete the folder.

Where the command refuses, change nothing in the bucket. Check the commit, the file's path, the bucket's name and the login, and if all four are right, stop and tell the owner.

A mistake in how the figures are worked out is mended by a pull request that adds a dated line under `## Mends` of the written test and reports both sets of figures. The mended code runs on a commit made on top of step 1's. A mistake in how the run traded goes to the owner.

#### List a load

Add a `[[load]]` entry in the pull request that reports the run, a failed run included. It holds the record's number, its SHA-256 and the time the store gave it, which the command prints, and a link to the pull request. That entry is the second trace of a record only the bucket holds. Add its pin to `HELD_OUT_ROWS` in `tests/test_data_files.py` too.

Before the merge, run the command from the branch that holds the entry. It refuses a wrong SHA-256 or number, and prints both times where the entry's differs from the store's. A wrong SHA-256 or number that merges refuses every later load, and entries are never edited, so only the owner can then say what to do.

Commit it after the last repeat, or merge it before the next load. The step refuses a list that differs from `main`'s.

#### When a load is refused

Every refusal of a load comes before a price is read. A run already under way can also be refused a read, as the last two rows say. Only the last three rows leave a record, or may.

**Table:** What a refusal asks of a person

| What it says | What to do |
| --- | --- |
| No window overlaps the span | Add a window first, or read the prices without the step. A window later added over those dates needs that read as a `[[read]]` entry |
| Uncommitted changes, or a commit GitHub does not hold | Commit, and push |
| The list or the written test differs from GitHub's `main` | Merge the change, or merge `main` into the branch |
| GitHub did not answer | Sign in with `gh auth login`, or wait, and run again |
| The store did not answer, or no AWS login was found | Sign in to marketlake's account again, and run again. Nothing was recorded |
| The store is not the place, or holds other bytes than are listed | Check the bucket's name and the login. If both are right, stop and tell the owner |
| A record is missing | Put it back, as the next section says |
| A record cannot be read, or differs from the list | Change nothing at its key. Stop and tell the owner |
| An earlier load is of the same strategy and written test, or another is the newest of them | Name the newest, and why this one follows it |
| The folder the step copies files into is not empty | Give it a new empty folder. Leave the copy of the lake alone |
| This load's record would not read back | Nothing was stored. Mend the cause, such as a written test whose file name holds a character that cannot be printed |
| The lake lacks a session, or holds bars from another file than the window names | Copy the right lake, or add a window on the new file |
| The store gave no answer to the record | Run the command above. A record that landed late counts as a load, so the next try names it, and why |
| The lake's manifest changed, or a file of the lake is gone or damaged, since the load was recorded | The record stays and counts. Leave the folder alone during a run, and repeat the load with the reason. |
| A read is outside the record, or would open quotes | The run asked for a session, an instrument or a file the record does not name, or `data/splits.csv` has no row covering a pair of raw bars, which data would check against a day's quotes. Report no figure, and mend the cause |

#### Put a lost record back

These steps are for a key that holds nothing. A lost result under `ithildin-runtime/held-out/results/` is put back the same way, checked against the SHA-256 its report quotes. Where the key holds any blob, copy nothing and ask the owner, because that blob can be the record of another load. `<key>` is `ithildin-runtime/held-out/loads/` and the record's six-digit number, ending in `.json`.

1. Sign in as above, which signs in as the account's root user, and list the key's versions. The first list printed holds its versions, and the second its delete markers, which hold nothing. The newest entry of the two must be a delete marker, which is what a delete leaves. If a version of the record is the newest, stop and ask the owner.

   ```bash
   aws s3api list-object-versions --bucket <marketlake's backup bucket> --prefix <key> --query '[Versions[].[VersionId,LastModified,IsLatest],DeleteMarkers[].[VersionId,LastModified,IsLatest]]'
   ```

2. Download every version on the first list into an empty folder, each to a file of its own, and check that each has the SHA-256 the load's entry on the list holds. Do this before anything is written. A version with another SHA-256 is another load's record, so stop and ask the owner.

   ```bash
   aws s3api get-object --bucket <marketlake's backup bucket> --key <key> --version-id=<version> <folder>/load-<version>.json
   ```

   ```bash
   shasum -a 256 <folder>/load-*.json
   ```

3. Where step 1 lists no version, or the list holds no entry for the load, stop and ask the owner. The step stays refused until the owner rules.
4. Create the key from one of the downloaded files. S3 refuses the write if a blob has reached the key since step 1. That refusal means stop and ask the owner.

   ```bash
   aws s3api put-object --bucket <marketlake's backup bucket> --key <key> --body <folder>/load-<version>.json --checksum-algorithm SHA256 --if-none-match '*'
   ```

5. Sign out with `aws logout --profile <the profile>`, here and wherever a step above says to stop.

The record gets a new time, so the entry keeps the first one, and the command prints both. Never create anything else at an old number.

#### What a held-out window costs

1. The price of a step that holds by convention is that a script reading the lake or a price file itself leaves no record, as most of the listed reads did. [#926](https://github.com/l3a0/ithildin-runtime/issues/926) holds the check on the platform's own reads.
2. A load that fails after its record is stored counts as a load. That errs toward calling a window spent.
3. Nothing notices that the newest records were deleted before their entries reached the list, and the next loads take their numbers. Only the bucket's old versions then hold them.
4. A load needs a sign-in to marketlake's AWS account as its root user, which reaches the whole account. Sign out once the load is done.

### Count how often quotes would be refused

A decision before the close halts unless its strategy writes, under `[data.quotes]`, the oldest quote it may read and the widest spread. This command counts what each choice would have refused on past sessions, which bounds each limit from below. The bounds from above, and the steps it counts at, are on [#133](https://github.com/l3a0/ithildin-runtime/issues/133), [#583](https://github.com/l3a0/ithildin-runtime/issues/583) holds a run at the 18 decision times [#578](https://github.com/l3a0/ithildin-runtime/issues/578) plans for the drill strategy, and [When the age is measured](architecture/03-context-and-scope.md#when-the-age-is-measured) says why the age is judged again at the gate.

#### Run the command

It reads a folder that holds a copy of marketlake's lake, so it needs no credential, and it writes nothing but what it prints.

```bash
uv run python -m ithildinruntime.runtime.quote_refusals --lake <folder> --instruments <ticker> <ticker> --from <YYYY-MM-DD> --through <YYYY-MM-DD> [--decision <time> ...] [--normal-status <status>]
```

1. The folder needs `manifest.jsonl`, `quarantine.jsonl`, `actions/corporate_actions.jsonl`, each file under `reference/` that the manifest lists, and each instrument's sealed quotes, `quotes/ticker=<ticker>/date=<YYYY-MM-DD>.parquet`, for every session from `--from` to `--through`. Each file must have the SHA-256 the manifest records.
2. `--normal-status` is needed only for a session no row of `data/quote_kinds.csv` covers, and a run without it stops naming the first such session. It is the security status a stand-in row states for each such session. The stand-in also holds a placeholder for the price kind, the last sale's kind, the venues and the volume, so no session it covers is refused for an unstated kind. Once a row covers every session, leave it out.
3. `--decision` takes one or more times to read at, each written `HH:MM` on New York's clock, such as `10:00`, or `close-N` for N minutes before the close, such as `close-20`. These are the two forms a strategy's schedule holds. Without it a run reads at close−20. A time places on each session as a plan places it, so a time on New York's clock at or after a half day's close, such as 13:00 or 15:40, skips that session, and what it prints counts the skip. A time before the open or past 16:00, a time that is neither form, and a time given twice each refuse the run before anything is read.
4. A run reads each session once for each age at each time. One time takes a minute or more, and each further time adds about as long again.
5. A run that refuses prints one line to stderr, nothing to stdout, and exits nonzero. A session the manifest lists no quotes for, a file the manifest lists and the folder lacks, and a file whose bytes differ from the manifest, each refuse the run, because none is a refusal a decision would meet.

#### Read what it prints

Every table is exploratory, and none holds a price. A run of one time prints the tables below. A run of several times first prints a table with one row per time, then the tables below once for each time, each section with its own count of sessions and its own bound.

**Table:** What each column of the first table of a run of several times holds

| Column | What it holds |
| --- | --- |
| Sessions read | The sessions a decision at that time falls in. |
| Skipped, closed early | The half days that closed at or before that time. |
| Refused at the widest steps, and at the send | The sessions refused at 900 seconds and 0.01 of the midpoint, at the decision and at a send 30 seconds after. No step the command counts at lifts these. |
| Narrowest age, and at the send | The smallest age at which, and at every larger one, no session outside those is refused, with the spread at its widest. |
| Narrowest spread, and at the send | The same for the spread, with the age at its widest. |

In the sessions read, at each time run, a limit at or above the narrowest step in every row refuses no session that 900 seconds and 0.01 of the midpoint would pass. Each step is counted with the other at its widest, and it is fitted to those sessions, so a session not read can still be refused. Its price is that a limit above the one a strategy writes lets quotes up to that age or spread through at every decision, not only in the sessions it rescues. The table also leaves out the cutoff, and its send columns count every instrument listed, including one the gate at the send does not judge, such as USO for the drill strategy, which orders only GLD. A session counts once at a time however many of its decisions a schedule holds, because a session's decisions share its quotes' conditions.

1. **What refuses a session at every step** lists the reasons no step the command counts at lifts, such as a crossed quote or a status that is not normal, or says that none does. A reason a quote gives counts once for each instrument and session it refuses, and each kind of fault of the read once for each session.
2. **Refusals by age** counts the sessions refused at each age, at the decision, at a send 30 seconds after it and at the market-on-close cutoff design.md proposes, close−12. Under the rule [#582](https://github.com/l3a0/ithildin-runtime/issues/582) proposes, a decision at or after close−20 of its own session sends a market-on-close order, and the cutoff refuses one sent after it. So the cutoff column counts only the sessions where the decision falls at or after close−20 and its send, 30 seconds later, at or before close−12, with their own bound, and is left out, with a line saying why, at a time where none does. No send has been measured, so a quote refused at a send t seconds after the decision under an age a is refused at the decision under a − t. The cutoff bounds a market-on-close order under caps of close−12. Another order, or one on a simulated account, can meet the gate up to the close, where the gate refuses a quote past its age.
3. **Refusals by spread** counts the sessions refused at each spread, at the decision. In both tables a cell gives every session refused, then those refused for that step's own reason, which can include sessions refused for another reason too, then those reasons by instrument and session, or by session for a fault of the read.
4. **What the quotes read hold** counts, over each quote read at the widest age, stamps later than their capture, sides whose size is zero or missing, and the status and realtime flag of each, which the row of `data/quote_kinds.csv` states.
5. **Ages at the decision** gives the least, median and most age of each instrument's quote and of its capture at the decision's time.
6. **Faults of the read** lists each fault of the sealed read, by session and by the ages it fell at.

### Work out a strategy's gap terms

A gap term in a strategy's `[cost]` section says what an order pays between the quote's midpoint and its fill. `chan_bollinger`'s orders fill in the closing auction and no such fill has been recorded, so half the quoted spread at close−20 stands in for it. This command works the stand-in out from recorded quotes, so anyone holding the same copy of the lake gets the same figures. It serves only a strategy that decides at close−20 and sends every order to the closing auction, and it refuses one whose `[execution]` section holds anything but `order = "market_on_close"`. It does not check the time the strategy decides at, so whoever runs it does.

#### When to run it

Run it before a strategy's first registered sample opens, and never to change a term while one is open, because a changed term closes the sample. Run it again once fills in a closing auction exist, to compare the stand-in with them.

#### Run the command

It reads the folder [Count how often quotes would be refused](#count-how-often-quotes-would-be-refused) reads, so it needs no credential, and it writes nothing but what it prints.

```bash
uv run python -m ithildinruntime.runtime.quoted_spread --lake <folder> --strategy <name> --from <YYYY-MM-DD> --through <YYYY-MM-DD>
```

1. It reads each session once at close−20, under the maximum age and widest spread the strategy's own file writes, so a run over 30 sessions takes under half a minute.
2. A session it cannot read sealed, or a file whose bytes differ from the manifest, stops the run with one line on stderr.

#### Read what it prints

Every figure is exploratory, and none is a price.

1. **The first line** counts the sessions read and those refused, by reason. A refused session counts for no instrument, because no order follows a refused decision.
2. **The first table** gives each instrument's mean of half the spread as a share of the midpoint, its standard error, and the term to write, which is the mean rounded up to two significant digits so that it never understates.
3. **The second table** gives what buying and selling the strategy's gross dollars of one leg costs under every term its file already holds, fees and gap together, as a mean that is not rounded up. Write the new gap terms in the file first, then run the command again to read it.

### Measure the capture lag

Every read of quotes keeps only captures that landed 15 seconds before its
decision, the constant `CAPTURE_LAG` in `data/cycles.py`. [Why every read cuts 15 seconds before its decision](architecture/03-context-and-scope.md#why-every-read-cuts-15-seconds-before-its-decision)
says what bounds it. The measure behind it is one day, so measure again after
anything that could slow an upload, such as more tickers captured.

#### Run the command

It is marketlake's, and runs on marketlake's VM, where the bucket's credential
is. It sends one listing request a page and writes nothing.

```bash
python -m lake.live_upload lag --date <YYYY-MM-DD>
```

1. It prints each segment's time from its cycle's start to the bucket, then a
   summary line with the count, the largest, and how many are over 90 seconds.
   That last count is marketlake's own bound, and the steps below read only the
   largest.
2. It reads the last seven days only. A day older than that lists no segments,
   because the bucket expires each segment seven days after upload.

#### Act on the largest

1. **13 seconds or less** needs nothing.
2. **Above 13 seconds** moves the constant up, in a pull request of its own,
   which is reviewed as a raised maximum age is. The new value stays above the
   largest measured with the second S3 rounds away to spare, so a backtest reads
   no row a live listing could not hold.
3. **A value that would stop a close−20 decision reading 15:39's quote** goes to
   the owner, since 15:39's youngest capture is 20.5 seconds old at 15:40.

Nothing runs this on a schedule. [#11](https://github.com/l3a0/ithildin-runtime/issues/11)
is asked for the alarm.

### Store the sealed rows of a session

Monitoring compares each quote a provisional snapshot used with its sealed row,
as [Who reads and who compares after the seal](architecture/03-context-and-scope.md#who-reads-and-who-compares-after-the-seal)
says. A command in the data worker's role reads those rows and stores them
beside the snapshot. [#11](https://github.com/l3a0/ithildin-runtime/issues/11)
schedules it over a window of recent sessions, which stands at five until the
comparison bound of [#11](https://github.com/l3a0/ithildin-runtime/issues/11)
sets it. A person runs it for one date once a run that exited 1 has left a
session owed and the cause its line names is fixed, after that session has
left the window.

#### Run it for one session

Run it on the environment's VM, inside the data container, after the day's
last decision and before the stop timer removes the containers at 17:30 New
York time. The command reads whole partitions in the container that serves
the session's decisions, so it waits until they are done. The container's
release must hold the command. On paper this is the owner's step.

```bash
sudo docker exec ithildin-data-1 python -m ithildinruntime.runtime.sealed_rows --date <YYYY-MM-DD>; echo "exit $?"
```

It prints one line for each provisional snapshot of the session, naming the
snapshot's key and what happened. A session with no plan, or no provisional
snapshot, prints one line saying it is owed nothing. A line from docker
itself, such as "No such container" or "is not running", means the container
has stopped, and its exit code is docker's, not the command's. An exit code
other than 0, 1 or 2 means the container stopped during the run, so run it
again after the next session's last decision. Otherwise read the exit code
with the table below.

**Table:** What the command's exit code means, and what to do next

| Exit | What happened | What to do |
| --- | --- | --- |
| 0 | Every snapshot got its record, or waits because marketlake's manifest does not list a partition yet | Nothing. If the session has left the window and still waits, no later run reads it, and the page for a missing record that [#11](https://github.com/l3a0/ithildin-runtime/issues/11) builds stands |
| 1 | A line names a fault, and nothing was stored for that snapshot | Fix the cause the line names, then run it again. A plan or snapshot of a format this release refuses stays owed until a step runs the release that wrote it, and none exists yet |
| 2 | A setting, the date, the session table, the security master or the mirror's folder stopped the command before it read anything | Fix what the one line on standard error names |

A run by date never writes the record that says a day never arrived. Only the
scheduled run writes it, at the end of its window, for partitions the manifest
never listed. The command's docstring, in `runtime/sealed_rows.py`, lists what
each exit code covers.

### The processes a VM runs

Each component runs as its own process, from a command that `pyproject.toml` installs. The host's units start them, which [#202](https://github.com/l3a0/ithildin-runtime/issues/202) builds, so a person runs one only to try it. [The supervisor](architecture/05-building-blocks.md#package-layout-and-the-import-rule) explains why the supervisor starts no worker itself.

**Table:** The commands a VM runs, and what each does

| Command | What it does |
| --- | --- |
| `ithildin-supervisor` | Holds every strategy after a stop that left no clean-shutdown record, writes the day's plan and the local release file, halts the run past an order's deadline, reports to the session-ready check, and writes the run's stop after the run's end, the later of the close and the plan's last ping-only entry |
| `ithildin-data` | Starts the time servers, waits for the day's plan and cuts each decision's snapshot |
| `ithildin-alpha`, `ithildin-cost`, `ithildin-risk`, `ithildin-portfolio` | Wait for the day's plan and run their stages |
| `ithildin-execution` | Starts the time servers, waits for the day's plan, recovers, sends and reads the broker after the close, and runs the kill switch's pass at every start before the run's stop and on each pull |
| `ithildin-monitoring` | Starts the time servers, waits for the day's plan, pages each decision's stored halts and flags once, and each target a limit cut below what its strategy holds once a session for each set of limits and depth, pings the dead-man check after each decision and at each ping-only entry of the plan, watches the clock, the supervisor's heartbeat and the VM's memory and CPU between decisions, and pages the load the release fixes |
| `ithildin-forwarder` | Reads the host's journal from where it left off and pages each alarm line a runtime unit writes to the environment's push topic, one page per cause. One runs per host, and a journal that ends stops it with an error, so its unit restarts it |
| `ithildin-release-replay` | On paper alone, replays an open sample's sessions under paper's newest release for one try of a night, as [A new release over an open sample, on paper](architecture/06-runtime.md#a-new-release-over-an-open-sample-on-paper) says. It does nothing outside 17:45 to 08:40 New York time. A timer starts it, outside the run, and a try that ends with 1 is tried again at the next quarter hour |
| `ithildin_provision.py ship` | Reads the host's journal after its own cursor and writes each platform unit's lines to the environment's log group. It runs from the host's own script rather than a command `pyproject.toml` installs, from boot to shutdown and outside the run, on a VM on AWS alone, as [Turn the log store on](#turn-the-log-store-on) says |

#### What a command reads

A command reads one environment variable, `ITHILDIN_SETTINGS`, which names a TOML file the VM's provisioning step writes in memory-backed storage. The file names the environment, the mirror's directory, marketlake's bucket and prefix, the resolved release pin file and the local release file, the unit user's AWS credential file, which is the one credential the command reads, and may name the local heartbeat file. `runtime/settings.py` lists each key. The forwarder's file holds keys of its own: the environment, the memory-backed file that holds the push topic's address, the directory that holds its cursor, its count of pages a day and its marker of a refused push, and optionally the journal's directory and the heartbeat file the host's watchdog reads. Monitoring's file holds a worker's keys and four of its own: the files that hold the push topic's address and the dead-man check's ping address, its own state directory for its count of pages a day and the time of its last push refused with no claim behind it, and the forwarder's state directory, mounted read-only, whose marker and count it reads. It refuses to start without that directory, or with one it cannot read, because a refused push would then read as none. Everything else about an environment is in the release's table in `runtime/deployment.py`.

Execution also reads five variables its unit hands in: `ITHILDIN_VM`, `ITHILDIN_CONTAINER`, `INVOCATION_ID`, `ITHILDIN_RESTARTS` and `ITHILDIN_STARTED`. The first four name the runner the send stage's claim names, as [Who takes over a dead send stage](design.md#rule-9-fifth-item-who-takes-over-a-dead-send-stage) says, and the fifth is the time the unit started this start. None is required to start. A missing or malformed one leaves the claim naming no runner, and execution alarms that it does. During a session, a missing container name or restart count, or a missing boot id, brings execution up halted, as `runtime/restarts.py` says.

#### What each exit code means

After any boot, inside 09:00 to 17:30 or outside it, take the four reads in [What each reason of a withheld ping asks](halts-and-drills.md#what-each-reason-of-a-withheld-ping-asks) before the supervisor's first start, or at once where the boot already started it, because a reboot drops each withhold. After a boot, every row below that starts the supervisor's unit again comes after those reads.

**Table:** Each exit code of a command, and what a person does about it

| Code | Meaning | What a person does |
| --- | --- | --- |
| 0 | The run's stop is stored, SIGTERM ended a worker, or it is a weekend, a day the dead-man check expects no ping | Nothing |
| 2 | A setting is missing or malformed, the credential file it names cannot be read, or the release pin file is missing or empty. The one line on standard error and an alarm line name it. For a worker's unit it also means the local release file is missing or holds no one digest, and for the supervisor's or the forwarder's unit a pin file that is missing or holds no one digest, which only the unit's own line names | Fix the settings file, the credential file or the pin file, then start the unit again. For the release file after the stop timer's 17:30, or after a boot outside 09:00 to 17:30, start the units as [After the stop timer's 17:30](#after-the-stop-timers-1730) says, then the supervisor's unit. Inside the session, read the supervisor's unit and its alarm instead, and the path unit starts the worker once the supervisor writes the file. |
| 3 | The supervisor halted the run, past an order's deadline, on a journal or a deadline it could not read, or on halts standing in for an earlier halt of the run, or ones it could not read. It also ends with 3 where it was asked to stop before a run's halt it could not store, or any halt in its place, had landed, whose alarm says nothing records the halt. It also ends with 3, with no alarm of its own, at the stop of a run that already holds a halt, such as the one a restart cap stores | Read the alarm and settle each order it names at the broker. Where no alarm came, the run already held a halt, and `ithildin halt explain --account <a>` names it. The next session's start holds every strategy. Where the alarm says nothing records the halt, leave the supervisor's unit stopped for the rest of the session, since a start in this session judges the run afresh and stores the run's stop unless an order is still late. Keep the kill switch pulled until each position is confirmed at the broker, and clear it by the second rule of [Every kill switch pull in these steps](#every-kill-switch-pull-in-these-steps), which also waits for execution's cancels and for a send still running |
| 4 | A result was still missing an hour after the close, monitoring had not recorded a ping-only entry an hour after its time, the outcome match had not run since thirty minutes after the close, the retiring check had not judged the session, or a blob a stored halt names was still not stored an hour after the close | Read the alarm, which names each stage and decision, or each ping-only entry, or the outcome match, or the retiring check, or each blob a stored halt names with the halt that names it, or by its key a waiting instance's halt that cannot be read. For a blob, the worker that holds it keeps retrying it until the stop timer at 17:30 ends that worker. Its unit kills it after its stop timeout, about ten minutes for execution and about five for any other worker, and a blob still not stored then is lost, so the next session's start holds every strategy. Read whether it has landed with `ithildin halt explain --account <a> <deployment>/<run>/<decision>/<stage>` on the stage and decision the alarm names, with the decision written as `YYYYMMDDTHHMMSSZ`, which prints `capture stored since the halt` or `capture not stored` for each blob. Where the alarm says the halt is the one the instance waiting on `execution/send` stored, read each blob as the stall's row in [Halts and drills](halts-and-drills.md) says instead, because `ithildin halt explain` reads the runner's result, which names none of that halt's blobs, and read a waiting instance's halt named by its key as that row says. Where it lands first, start the supervisor's unit again on this boot before midnight in New York on the run's day, taking [After the stop timer's 17:30](#after-the-stop-timers-1730) first after 17:30, and run no `ithildin stop clear` on the account before that, as the stall's row in [Halts and drills](halts-and-drills.md) says. For the match, the supervisor's earlier alarm `A retiring check, an outcome match, or the check of orders back to their causes has stopped` names why it could not run: fix that cause, then start the supervisor's unit again before midnight in New York on the run's day, which stores the stop. For an entry, read monitoring's unit and its `MONITORING` lines in the host's journal. After the stop timer's 17:30, or a boot outside 09:00 to 17:30, take [After the stop timer's 17:30](#after-the-stop-timers-1730) first, since monitoring then starts through the supervisor and not by its own unit. Otherwise, start monitoring if it stopped, or restart it where it runs, since only its watch records the entry and it may have hung. Either way, monitoring must start before midnight in New York on the run's day, under the rule in [What each reason of a withheld ping asks](halts-and-drills.md#what-each-reason-of-a-withheld-ping-asks). A later start serves the next run, whose ping the stalled run's owed pages no longer hold back, so take that rule's four reads before it. Beside that, a `MONITORING` line whose `record` reads `not read` or `not record` shows a store that would not read or take the entry's record at least once. Read the line's `why` first. A `not record` line whose `why` reads `ChecksumMismatch` means the record's bytes did not match their hash on the way to the store, which is no fault of the credential or the bucket, and the next tick sends the record again, as `test_a_record_refused_by_two_kinds_of_error_writes_a_line_for_each` in `tests/test_monitoring.py` shows. Any other `why` asks for a check of the store credential of monitoring's unit and the bucket. On another boot, as after a reboot, take that rule's four reads before the supervisor's first start, or at once where it has already started, because a reboot empties both state directories, which drops each withhold kept there, and that start lets monitoring ping. Then start the supervisor's unit, since only it writes the release file, and the host's path unit starts monitoring and the other workers once it does. That start pages that the machine changed mid-session, holds no strategy unless it is the session's second change of machine that no deploy explains, as the row for [a machine that changed mid-session](halts-and-drills.md#alarms-of-the-supervisor-and-the-commands) says, and stalls again at once. Check that monitoring's unit runs, and start the supervisor's unit once more when the record lands, before that midnight, which stores the stop and pages no more. A start that stalls again before the record lands adds no halt, as `test_a_second_stall_on_the_new_boot_says_the_standing_halts_stay` in `tests/test_supervisor.py` shows, and can be repeated before that midnight. `test_another_boot_starts_the_supervisor_first_then_again_once_the_result_lands` in `tests/test_supervisor.py` shows this order. Start the supervisor's unit again once every missing result and record lands and every blob a stored halt names is stored, before midnight in New York on the run's day, which stores the stop, or the run's halt where one is owed. Where the stall alarm says each strategy this start's alarms name as held stays held while a halt no clear has released is there, the later start still stores the stop. A start of any unit after that midnight runs the next day instead, which on a weekend starts no run, and a start on another boot also pages that the machine changed, and holds nothing. A worker unit started on a day with no run waits for that day's plan, so stop it again. Otherwise the next session's start holds every strategy |
| 5 | The hold check after an unclean stop could not finish, or this start could not be recorded or its records read, so no plan and no release file are written. Workers this machine released earlier in the session run on with no supervisor, and no other worker starts | Read the alarm, which names what failed, and start the supervisor's unit again once the cause is fixed. The strategies it held stay held after a later start succeeds, and each later start alarms on them until they are cleared. An alarm that says the check stored no halt of its own means it held nothing, though a halt written earlier may still stand: pull the account's kill switch |
| 6 | The supervisor could not store the day's plan or write the local release file, or a worker found a plan it cannot read or one of another mode, or, for execution, a run's day the session table cannot place, such as a weekend or a date past the table's range, or a run that names no date. A worker but execution, or the supervisor, also ends with 6 where a strategy file the deployment names does not load. Every process ends with 6, execution, the evening step and the overnight replay included, where nothing says what the account runs or its strategy bundle is refused. The supervisor then writes no local release file, so on a host no worker starts on that release. Where the supervisor ends this way, workers this machine released earlier in the session run on with no supervisor until a person starts its unit and the start succeeds. A start on a release other than the stored plan's ends with 6 again | Read the alarm, which names the step. A plan of another release means a pin moved during the session. Where nothing says what the account runs, or a bundle is refused, follow that alarm's row in [Alarms of the supervisor and the commands](halts-and-drills.md#alarms-of-the-supervisor-and-the-commands). Where a strategy file does not load, pull the kill switch at once with `--name strategy-unloaded`, as the supervisor's alarm and [Every kill switch pull in these steps](#every-kill-switch-pull-in-these-steps) say, and clear it once a start of the supervisor's unit writes the local release file again, execution's cancels for the pull are done, and the send of each decision already due has ended, as that section's second rule says. On paper the clear also waits until the owner has read a passing record of the `named-pulls` drill. `sudo stat -c %y /run/ithildin/release/release` prints a time after that start once it has, because a start that fails leaves the earlier file. Its row in [Alarms of the supervisor and the commands](halts-and-drills.md#alarms-of-the-supervisor-and-the-commands) says when a start in this session helps. Otherwise start the unit again once the cause is fixed. Execution's unit restarts it on its own, and the alarm repeats until the cause is fixed |
| 7 | SIGTERM ended the supervisor before the run's stop was stored, so nothing watches the rest of the session. It alarms | The host restarts it only after a SIGTERM from outside systemd. After a `systemctl stop` or a shutdown, start the supervisor's unit by hand, after the stop timer's 17:30 or a boot outside 09:00 to 17:30 once the units the stop also stopped run, as [After the stop timer's 17:30](#after-the-stop-timers-1730) says. A `systemctl stop` of it during a session, once it has written this boot's release file, also stores the run's halt and a restart cap record, or else pages to pull the kill switch. Where it stored the halt, the next session's start holds every strategy, as [Read a component that reached its restart cap](#read-a-component-that-reached-its-restart-cap) says. |
| 8 | A container's restart switch did not read on, so its unit's start refused a restart and the unit stays down. Execution's unit never ends with 8: it restarts halted instead | Read why it crashed, then follow [Turn a container's restarts off](#turn-a-containers-restarts-off). The unit waits for the next session's start, or for the owner to start it by hand on the VM |
| 143, from the forwarder or execution | SIGTERM ended the process, which its unit counts as a clean end, so the host pages nothing. The forwarder always ends this way at a stop, and execution does where the stop lands in the first seconds of its start | Nothing after a planned stop, such as 17:30's or a VM's replacement. Otherwise find what stopped it. A unit stopped by hand stays down until somebody starts it, and [After the stop timer's 17:30](#after-the-stop-timers-1730) says what a start that late needs |
| 1, or any other | A failure, whose traceback is in the host's journal, or a run's halt the supervisor could not read or store, which alarms | The host restarts it. Read the journal. Where the alarm says the run's halt could not be stored, each strategy the alarm names is halted in its place, and pull the account's kill switch first. A start in this session that finds one of those halts stores the run's halt from it and ends with 3, and one that cannot read those halts at the stop stores no stop and ends with 1. A restart that ends with 5 or 6 does not try the halt again, and the host does not restart one that a `systemctl stop` or a shutdown ended, so where `systemctl status` shows the unit is not running, start it by hand in this session once the store answers. A start in a later session holds every strategy instead. Where no halt of any strategy could be stored in its place either, the supervisor does not end: it tries the halt again on each tick until one lands, and alarms once it does, unless it is asked to stop, when it ends with 3. The store alarms on each try it fails. |

The host restarts a process that ends with 1 or 7, or that a signal ends, such as one killed for running out of memory. The supervisor's unit carries `RestartPreventExitStatus=2 3 4 5 6 8`, each worker's but execution's `RestartPreventExitStatus=2 6 8`, and the forwarder's `RestartPreventExitStatus=2 8`, so a setting, a halt, a stall, a failed hold, a plan it cannot run, a strategy bundle that is refused or a strategy file that does not load raises its alarm once rather than once for each restart, and spends none of the day's restarts. A restart its switch refused, which ends with 8, stays down the same way. Execution's units restart on any exit until the stop timer stops the run's units, with no start limit, so a cancel and the kill switch are served again once the cause of an exit is fixed. While execution ends with 2 or 6 it serves neither, and its alarm says to check the account's orders and positions on the broker's own site, or on shadow says no step waits at a broker, since the simulated broker has none. The units are under `host/<environment>/systemd/`, or in the release's image where [option 2's switch](architecture/07-deployment.md#which-environments-take-the-releases-layer-from-the-image) is on, as [Rule 7](architecture/07-deployment.md#rule-7-systemd-keeps-every-process-running-up-to-a-limit) says.

A unit that reached its start limit refuses a start by hand. Its page says it reached its start limit, and `systemctl status` shows it failed with the result `exit-code`, with "Start request repeated too quickly" in its journal. The result reads `start-limit-hit` only once a start by hand has been refused. Clear it first, then start it, as the start timer's service does for every unit each morning.

```bash
sudo systemctl reset-failed ithildin-supervisor.service
sudo systemctl start ithildin-supervisor.service
```

A worker's unit takes its instance's name, such as `ithildin-data@1.service`, in the same two commands.

#### After the stop timer's 17:30

The stop timer's service stops every unit of the run at 17:30 New York time, the forwarder, the watchdog and the workers' path unit included, and removes the run's local release file. A boot outside 09:00 to 17:30 starts none of them. A start of the supervisor's unit alone then brings back none of the three, so no alarm line pages and no worker starts, and a worker's unit started by hand, monitoring's included, ends with 2 until the supervisor's first start writes the release file again. Start the three first, before the supervisor's first start, and start monitoring and every other worker only through the supervisor: the path unit starts them once the supervisor writes the file. After any boot, inside 09:00 to 17:30 or outside it, take the four reads in [What each reason of a withheld ping asks](halts-and-drills.md#what-each-reason-of-a-withheld-ping-asks) before the supervisor's first start, or at once where the boot already started it, because a reboot drops each withhold, so the supervisor's first start lets monitoring ping.

```bash
sudo systemctl start ithildin-forwarder.service ithildin-watchdog.service ithildin-release.path
```

Once the work is done, stop the run again, so the next morning's start finds nothing running.

```bash
sudo systemctl start ithildin-stop.service
```

The morning start fails and pages where it finds `ithildin.target` or any unit of the run already running, because that may run on the last run's release. Stop the run as above, then start the morning's service.

```bash
sudo systemctl start ithildin-start.service
```

The stop service waits for every unit of the run to stop, for a bound past the longest unit's own stop. It fails and pages where one is still running then, and still removes the release file. Where systemd cannot say which units still run, it fails, pages and keeps the file. Its journal, `journalctl -u ithildin-stop.service`, names each unit left, or says the units could not be listed. In the second case, and where the morning start says it could not tell what runs, read `systemctl list-units 'ithildin-*'` and `systemctl is-system-running`, stop each unit still running by name, then start the stop service again. Where it was the morning start that could not tell, start the morning's service after it.

#### After a stop with no clean-shutdown record

A run that ended without its stop, such as one the host's timer ended, or a machine lost and not replaced before the run's end, holds every strategy at the next start. Where the machine was lost, take the four reads in [What each reason of a withheld ping asks](halts-and-drills.md#what-each-reason-of-a-withheld-ping-asks) before the supervisor's first start, or at once where the boot already started it, because a reboot or a replacement VM drops each withhold. The supervisor writes a halt into each strategy's halts folder, journals one `pause` naming the run, and alarms with the held strategies and today's cancel cutoff, when the closing auction stops taking cancels. The page names no position, quantity or order, because it leaves the platform for a third-party channel. So run `ithildin halt explain` on the laptop, which lists the journal's book with each order's broker id, and compare each position, working order, order with a cancel sent and order in doubt at the broker's site with it. Nothing on the platform cancels a held strategy's working orders that add to a position until [#306](https://github.com/l3a0/ithildin-runtime/issues/306)'s sort does, so cancel any such order at the broker's own site before the cutoff. A start at or after the cutoff pages that it passed, so confirm at the broker's site that no working order of a held strategy rests into the next session, and cancel any that does, other than an order of a close after a broker's own trade. A held strategy sends no new order. Clearing the hold is `ithildin halt clear --account <a> <strategy>/<name> --reason <why>`, once for each strategy's halt. A hold that stands past its own start alarms again at each later start, naming each strategy still held. A pause covers only what it names, so a later start whose start records cannot be read, or the run's own end after a pause written in its session, holds again. A start records itself only once its hold has finished, so start records that cannot be read hold today's run too, since a failed read is missing input. A machine replaced or rebooted mid-session holds nothing, unless it is the session's second change of machine that no deploy explains, which holds every strategy. Its supervisor's first start pages that the machine changed, telling a person to confirm each position and working order at the broker's site, and execution there trades, as the row for [a machine that changed mid-session](halts-and-drills.md#alarms-of-the-supervisor-and-the-commands) says. Every alarm is a line starting `ALARM` in the host's journal, and reaches no person until [#202](https://github.com/l3a0/ithildin-runtime/issues/202) runs the forwarder's unit, which pages each line to the environment's push topic.

### Set up the test environment

The test environment is the bucket, queues and roles that `publish.yml`'s `aws` job runs the store and queue suites against, in real S3 and SQS. [#78](https://github.com/l3a0/ithildin-runtime/issues/78) holds the plan it was built from, and [What an environment holds](architecture/07-deployment.md#what-an-environment-holds) says what test is for. The configuration sits under `infra/`.

1. `infra/test/bootstrap/` holds what CI needs before it can run: the state bucket, GitHub's OIDC provider, the apply role, the test role, and a budget alarm with the account's alarm topic. The owner applies it.
2. `infra/test/` holds the test bucket and the queues and rules `infra/test/routes.json` lists. `.github/workflows/infra.yml` applies it after each merge that changes `infra/`, `host/`, `.ubuntu-version` or the workflow, and on a manual dispatch from `main`. The owner applies it once by hand, before the merge that adds it.

#### Reach the test account

Every command below runs as `OrganizationAccountAccessRole`, which AWS Organizations creates in each account it creates, and which the test bucket's policy admits. AWS refuses to let a root sign-in assume a role, so the role is reached from an IAM user in the management account, `ithildin-owner`.

1. The user holds two grants and no access key. One is `sts:AssumeRole` on the test account's `OrganizationAccountAccessRole`, and the other is AWS's managed `SignInLocalDevelopmentAccess`, which `aws login` needs. The owner sets its console password and MFA device in the IAM console, signed in as the management account's root user as [Where these steps run](#where-these-steps-run) says.
2. `aws login --profile ithildin-owner` signs it in from the laptop, through the browser, with no long-lived secret on disk.
3. An AWS CLI profile in `~/.aws/config` assumes the role from it, used with `export AWS_PROFILE=<profile>`.

```ini
[profile <profile>]
role_arn = arn:aws:iam::<test account id>:role/OrganizationAccountAccessRole
source_profile = ithildin-owner
region = us-east-1
```

OpenTofu's AWS provider cannot read an `aws login` session through that profile, so run OpenTofu with the role's short-lived keys in the shell's environment, with `eval "$(aws configure export-credentials --profile <profile> --format env)"`, then `unset AWS_PROFILE` and `export AWS_REGION=us-east-1`. While `AWS_PROFILE` stays set, OpenTofu still tries the profile and fails the same way, and the exported keys carry no region, so the AWS CLI commands below take it from `AWS_REGION`.

1. The keys act as the account's administrator until the time `AWS_CREDENTIAL_EXPIRATION` names, at most an hour after they were made. They enter no tracked file, and the AWS CLI keeps a copy under `~/.aws/cli/cache/`.
2. They live in the shell that ran the export, so a new terminal tab needs the three commands again.
3. When the steps are done, run `aws logout --profile ithildin-owner`, then `rm -f ~/.aws/cli/cache/*.json`, then close every tab that ran the export. That removes the copies on the laptop. AWS still honours the keys until they expire, so if a copy may have left the laptop, revoke the role's active sessions in the IAM console.

#### Set it up, before the merge that adds it

The order matters. Each step needs the one before it.

1. Signed in to the management account as its root user, as [Where these steps run](#where-these-steps-run) says, create the AWS organization, with a new, empty management account that holds nothing else, and the test account as its first member, with centralized root access on. Then, signed in to the management account's console as [Where these steps run](#where-these-steps-run) says, open Cost Explorer in Billing and Cost Management once, which turns it on for the organization. No API can turn it on, and until it is on AWS refuses the bootstrap's budget with "is a linked account".
2. Set the repository's OIDC subject template to include `repo`, `context` and `job_workflow_ref`, with `gh api -X PUT repos/l3a0/ithildin-runtime/actions/oidc/customization/sub -F use_default=false -f 'include_claim_keys[]=repo' -f 'include_claim_keys[]=context' -f 'include_claim_keys[]=job_workflow_ref'`. Read it back with `gh api repos/l3a0/ithildin-runtime/actions/oidc/customization/sub` and check that `use_immutable_subject` still reads `true`. The board deploys through OIDC too, so dispatch it with `gh workflow run board.yml --repo l3a0/ithildin-runtime` and check that the run deploys.
3. Create the state bucket under a name of the owner's choosing, with `aws s3api create-bucket --bucket <state bucket>`. A new bucket comes encrypted and with public access blocked, and the bootstrap turns its versioning on.
4. Write the backend's file outside the repository, with `mkdir -p ~/.config/ithildin-runtime` and then `printf 'bucket = "%s"\n' <state bucket> > ~/.config/ithildin-runtime/test.tfbackend`.
5. Apply the bootstrap from the build's branch, with `tofu -chdir=infra/test/bootstrap init -backend-config=$HOME/.config/ithildin-runtime/test.tfbackend` and then `tofu -chdir=infra/test/bootstrap apply -var state_bucket=<state bucket>`. The apply prints the two roles' ARNs and the alarm topic's ARN.
6. Subscribe an address to the alarm topic and confirm it, by the steps in [Confirm an alarm email subscription](#confirm-an-alarm-email-subscription), with `<topic ARN>` the alarm topic's ARN and `<region>` `us-east-1`. The address is typed only at the command line, so it enters no tracked file and no OpenTofu state.
7. Apply the environment from the same branch, with `tofu -chdir=infra/test init -backend-config=$HOME/.config/ithildin-runtime/test.tfbackend` and then `tofu -chdir=infra/test apply`.
8. Run the delivery check below. If no event arrives, stop and do not merge, and read the rule's metrics as that check says, because the fix for the likeliest cause has a monthly price the owner decides on. The environment applied so far can stay in place, unused, until the owner decides.
9. Run `scripts/setup-repo.sh l3a0/ithildin-runtime`, which creates the `test` GitHub environment, limited to `main` with no reviewer, and adds the `infra` check to the checks a merge to `main` requires. The script also makes paper's `paper-vm` environment, limited to `main` with no reviewer. Step 5 of [Add paper's VM change role and the paper-vm environment](#add-papers-vm-change-role-and-the-paper-vm-environment) has a table of what any stop means. It comes after the `test` environment and the check exist, so step 10 goes ahead either way. Until the build's pull request merges, no other pull request can pass that check, because only the build's branch holds the workflow that reports it. Once it merges, an open pull request reports the check after its next push, such as a rebase onto `main`.
10. Set the three repository secrets the workflows read, with `gh secret set AWS_TEST_ROLE_ARN`, `gh secret set AWS_TEST_APPLY_ROLE_ARN` and `gh secret set TF_STATE_BUCKET_TEST`. Each command asks for its value, so none enters the shell's history. `tofu -chdir=infra/test/bootstrap output` prints the two ARNs again.

Applying before the merge means the first `aws` run on `main` finds the environment already there, and a failed delivery reaches the owner before anything merges.

Two checks follow the merge.

1. The merge's own `Infra` run is the apply role's first real plan, because steps 5 and 7 ran as the owner's role. Check that it ends with no changes to apply. A grant the apply role lacks fails that run with AWS's "access denied" naming the action, while the environment steps 5 to 7 applied keeps running. The fix is to add the grant in `infra/test/bootstrap/roles.tf`, merge it, and re-apply the bootstrap from `main` as step 5 says. That merge's own `Infra` run fails the same way, because the grant is not applied yet, so after the bootstrap apply re-run it with `gh workflow run infra.yml --repo l3a0/ithildin-runtime --ref main` and check that its `tofu apply (test)` summary reads "No changes."
2. In a checkout of `main`, run step 5's `init` and then `tofu -chdir=infra/test/bootstrap plan -var state_bucket=<state bucket>`, and expect no changes. Step 5 applied the bootstrap from the build's branch, and no workflow compares it with what merged.

After every apply of the bootstrap, this rollback's and the budget drill's included, check that the alarm topic still has its subscription, with `aws sns list-subscriptions-by-topic --topic-arn <alarm topic ARN>`, and expect one confirmed email subscription. A change that replaces the topic drops it, because the subscription lives outside OpenTofu state. If there is none, repeat step 6.

#### Check that an event reaches its queue

The smoke route's queue receives the event of every key that ends with `/smoke.json`. A write under `runs/` must carry `If-None-Match`, or the bucket refuses it.

1. Write a key with `aws s3api put-object --bucket ithildin-runtime-test --key runs/ci/owner-check-$(date -u +%Y%m%dT%H%M%SZ)/check/smoke.json --body "$(mktemp)" --if-none-match '*'`. The AWS CLI takes a body only from a file, and `mktemp` makes an empty one.
2. Find the queue with `aws sqs get-queue-url --queue-name ithildin-test-smoke`.
3. Receive with `aws sqs receive-message --queue-url <queue URL> --wait-time-seconds 20`, up to three times. One message names the key in its `detail.object.key`.

If no message arrives, wait five minutes after the write, because EventBridge's counts reach CloudWatch a minute or more after the event. Then read the rule's three counts for the last hour, with `aws cloudwatch get-metric-statistics --namespace AWS/Events --dimensions Name=RuleName,Value=$(aws events list-rules --name-prefix ithildin-test-smoke- --query 'Rules[0].Name' --output text) --start-time $(date -u -v-1H +%Y-%m-%dT%H:%M:%SZ) --end-time $(date -u +%Y-%m-%dT%H:%M:%SZ) --period 3600 --statistics Sum --metric-name <name>`, once each with `TriggeredRules`, `Invocations` and `FailedInvocations`. The `list-rules` call reads the smoke rule's deployed name, which is `ithildin-test-` and a hash, and prints `None` when no such rule exists. The `date -v-1H` form is macOS's.

CloudWatch answers a metric with no data with no datapoint rather than with zero.

- **`TriggeredRules` has no datapoint, or zero:** the rule never matched, so the bucket's EventBridge notifications or the route's pattern is at fault, and the queue's encryption is not.
- **`FailedInvocations` counts the write:** EventBridge matched and could not deliver. Delivery to a queue under SQS's own encryption works, as the smoke check showed in [run 45030575106](https://github.com/l3a0/ithildin-runtime/actions/runs/45030575106), so the likelier cause is a queue policy that does not list the rule. Read it with `aws sqs get-queue-attributes --queue-url <queue URL> --attribute-names Policy`, and expect the rule's ARN under `aws:SourceArn`. A merge that changed `infra/test/routes.json` and whose apply has not finished leaves the policy behind.
- **`TriggeredRules` and `Invocations` count the write and `FailedInvocations` has no datapoint:** the event was delivered and the receive missed it. Receive again, and read the queue's `ApproximateNumberOfMessages` with `aws sqs get-queue-attributes`.

The key's current version expires one to two days after the write, and the bucket is empty at least three days after the last write.

#### Clear a lock a failed apply leaves

An apply that fails or is cancelled halfway can leave the state locked, and the next apply then waits five minutes and fails with a message that names the lock's id.

1. Check in [the Infra workflow's runs](https://github.com/l3a0/ithildin-runtime/actions/workflows/infra.yml) that no apply is still running.
2. Clear the lock from the laptop with `tofu -chdir=infra/test force-unlock <lock id>`, after the same `init` as step 7 above.
3. Re-apply `main`'s current configuration with `gh workflow run infra.yml --repo l3a0/ithildin-runtime --ref main`. Re-running an old failed run would apply that run's older commit, and undo what merged after it.

#### Roll back a bad apply

- **`infra/test`:** revert the merge that changed it, in a pull request. The revert's merge starts an apply of the earlier configuration. A rule the revert removes from the `rules` list of `infra/test/routes.json` goes with it, and so do the queues of a reader it removes from the `queues` list, as [Environment rule 10](architecture/07-deployment.md#environment-rule-10-how-an-environments-infrastructure-is-applied) says of test.
- **`infra/test/bootstrap`:** no workflow applies it. Revert the bad change in a pull request, and once it merges, run step 5's `init` and `apply` again from `main`, from the laptop. Rolling back from an older commit alone would leave `main` holding the bad change, and the next apply from `main` would put it back. The revert's own `Infra` run happens under the bad bootstrap, so re-run it afterwards with `gh workflow run infra.yml --repo l3a0/ithildin-runtime --ref main` and check that its `tofu apply (test)` summary reads "No changes."

#### Drill the rollback

Run this once, after the first merge that applies `infra/test`, and record the result on [#78](https://github.com/l3a0/ithildin-runtime/issues/78), as [How a drill counts toward a gate](halts-and-drills.md#how-a-drill-counts-toward-a-gate) says.

1. Merge a pull request that changes the smoke queue's visibility timeout from 30 to 31. It changes the smoke entry of `QUEUES` in `tests/support/routes_file.py`, rewrites `infra/test/routes.json` with `uv run python -m tests.support.routes_file`, and changes the `visibility_timeout == 30` that `infra/test/tests/test.tftest.hcl` pins. A hand edit of the routes file fails the required `test` check, because a test there compares the file with what the generator writes. A new file without the new pin fails `tofu test`, and the required `infra` check then blocks the merge.
2. Check that the merge's `Infra` run ran its `tofu apply (test)` job, and that the job's summary lists `module.routes.aws_sqs_queue.this[…]` as an `update` of `visibility_timeout_seconds`. The summary hides each key, so the reader's name does not appear.
3. Read the value with `aws sqs get-queue-attributes --queue-url $(aws sqs get-queue-url --queue-name ithildin-test-smoke --query QueueUrl --output text) --attribute-names VisibilityTimeout`, and expect 31.
4. Merge the revert of that pull request, and expect step 2's job to have run again and step 3's read to show 30.

#### Drill the budget alarm

Run this once and record the result on [#98](https://github.com/l3a0/ithildin-runtime/issues/98), naming who saw the email and when, such as "the owner". The issue is public, so the record summarises what each command showed and never names the address, the account id, an ARN or a queue URL. The budget counts usage before AWS credits, so credits on the account do not hold the month's spend at zero and keep the drill from starting.

1. Wait until `TZ=UTC aws budgets describe-budget-performance-history --account-id <test account id> --budget-name ithildin-test-monthly` shows, in the entry whose `TimePeriod.Start` is 00:00 UTC on the first of the current month, an `ActualAmount.Amount` above 0.01 US dollars. Start step 2 only while at least 72 hours remain before 00:00 UTC on the first of the next month. The budget sets no start date, so each month's entry runs from 00:00 UTC on the first, as [AWS's `TimePeriod` reference](https://docs.aws.amazon.com/aws-cost-management/latest/APIReference/API_budgets_TimePeriod.html) says, and the month's spend counts from zero again then. `describe-budget`'s `CalculatedSpend` is not read here, because it can still show the last month's spend for a while after the month turns. Steps 3 and 5 each wait up to a day, and the 72 hours cover both with a day to spare.
2. In a checkout of `main`, run step 5's `init`, then `tofu -chdir=infra/test/bootstrap apply -var state_bucket=<state bucket> -var budget_limit=0.01`. Once the drift check is on, it reports the lowered limit as a difference and emails the confirmed address that step 3 watches within about 15 minutes, naming the log group `/ithildin/test/drift`. That email does not count for this drill. For up to seven hours after step 4 puts the limit back, a second difference in test sends no new page, so read the report in `/ithildin/test/drift` each day of the drill.
3. Wait up to a day for the email from AWS Budgets that names `ithildin-test-monthly` at the confirmed address. If none arrives, read `aws sns list-subscriptions-by-topic --topic-arn <alarm topic ARN>` and the topic's `NumberOfNotificationsFailed` metric in CloudWatch, and record the drill as failed. If the month turned while waiting, the record says so.
4. Whether or not the email arrived, put the limit back with the same `apply` without `-var budget_limit=0.01`, and check the subscription as the setup section says. Then read `aws budgets describe-budget --account-id <test account id> --budget-name ithildin-test-monthly` and expect `Budget.BudgetLimit.Amount` at 5, which it prints as `5.0`. If it is not 5, run the `apply` once more and read it again. If it is still not 5, the drill has failed. Skip step 5, and the record summarises the error the `apply` printed and names the limit read back.
5. Read `aws budgets describe-notifications-for-budget --account-id <test account id> --budget-name ithildin-test-monthly` until the notification's state reads `OK`, for up to a day. AWS Budgets refreshes its figures a few times a day. The drill fails if the state still reads `ALARM` after the day, or if `OK` first appears after 00:00 UTC on the first of the next month. That last reading does not count, because a spend of zero reads `OK` under any limit. The record names which failure it was.

The drill passes when the email arrived, the limit reads 5 and the state read `OK` before the month turned. AWS Budgets sends an email on actual spend once per budget per month, as [its best practices for alerts](https://docs.aws.amazon.com/cost-management/latest/userguide/budgets-best-practices.html#budgets-best-practices-alerts) say. So once the notification has read `ALARM`, whether or not the email arrived, the alarm sends nothing more until 00:00 UTC on the first of the next month, whatever the state reads. For the same reason the drill runs at most once in a month, because a second run gets no email. Every record, passed or failed, says the alarm cannot email until 00:00 UTC on the first of the next month, because the notification may have read `ALARM` even where no email came. A limit left below 5 is the one exception. It spends each month's one email on that month's first spend, so the alarm cannot email on real overspend until the limit reads 5 again and a new month starts, and the record says so.

#### Retire the test environment

The bucket module carries OpenTofu's `prevent_destroy`, and other environments will call it, so retiring test removes the bucket from test's state rather than editing the module. In this order:

1. Merge a pull request that removes the `aws` job from `publish.yml` and the `apply` job from `infra.yml`, so nothing writes to the bucket or applies to it again.
2. Wait until the lifecycle has emptied the bucket of its current versions, noncurrent versions and delete markers, which takes at least three days. `aws s3api list-object-versions --bucket ithildin-runtime-test --max-items 1` shows no `Versions` and no `DeleteMarkers` once it has. Until then, wait a day and check again.
3. Remove the bucket's resources from test's state, with `tofu -chdir=infra/test state list` and then `tofu -chdir=infra/test state rm` on each address under `module.bucket`. Then delete the empty bucket with `aws s3api delete-bucket --bucket ithildin-runtime-test`.
4. Destroy the rest of test, the queues and rules, with `tofu -chdir=infra/test destroy`.
5. The state bucket also carries `prevent_destroy`. Remove it from the bootstrap's state with `tofu -chdir=infra/test/bootstrap state rm aws_s3_bucket.state aws_s3_bucket_versioning.state`, and destroy the rest with `tofu -chdir=infra/test/bootstrap destroy -var state_bucket=<state bucket>`. The bootstrap's state stays in the bucket until the next step deletes it.
6. Empty the state bucket of every version and delete it, with `aws s3api delete-objects` on each version `aws s3api list-object-versions` names, and then `aws s3api delete-bucket`.
7. Delete the three secrets with `gh secret delete`, and the `test` GitHub environment under the repository's Settings.

### Set up the shadow environment

Shadow is the first environment a merge deploys to, so nothing it runs can start until its account holds a bucket, roles and routes. [#321](https://github.com/l3a0/ithildin-runtime/issues/321) holds the plan they were built from, and [What an environment holds](architecture/07-deployment.md#what-an-environment-holds) says what shadow is for. The configuration sits under `infra/shadow/`, in three parts.

1. `infra/shadow/bootstrap/` holds what a merge needs before it can apply or deploy to shadow: the state bucket, GitHub's OIDC provider, every role shadow runs, the role the VM image's build runs under, Auto Scaling's and EC2 Image Builder's service-linked roles where the account lacks them, the two permissions boundaries the session-ready check's roles must take, and a budget alarm at 75 US dollars a month with the account's alarm topic. The owner applies it.
2. `infra/shadow/bucket/` holds shadow's bucket, from `infra/modules/bucket`. Its settings are the owner's alone, so the owner applies it and no workflow does.
3. `infra/shadow/` holds the queues and rules `infra/shadow/routes.json` lists, shadow's VM with its group, network and launch template, and the session-ready check. `.github/workflows/infra.yml` applies it after each merge that changes `infra/`, `host/`, `.ubuntu-version` or the workflow, and on a manual dispatch from `main`. The owner applies it once by hand, before the merge that adds it.

Each role's grant, and why each role holds it, sits in `infra/modules/bootstrap/roles.tf`. Every role refuses the broker path, a recursive read of parameters, a write of any parameter under `/ithildin/`, a remote session or command on the VM, a change to the tag naming the environment on an EC2 resource that already exists, and any role in another account. Every role but the apply role also refuses each change that runs code on the VM: its launch template, its user data, its group, the group's refresh, and a machine image made, copied, restored, enabled or undeprecated in the account. The owner's role alone may open a Session Manager session on shadow's VM, and the same holds on paper's.

#### Reach the shadow account

Every command below runs as the shadow account's `OrganizationAccountAccessRole`, which AWS Organizations created with the account, and which shadow's bucket policy admits as the owner's role. It is reached the way [Reach the test account](#reach-the-test-account) reaches test's, from the management account's `ithildin-owner` user.

1. The user holds `assume-shadow-admin`, which allows `sts:AssumeRole` on the shadow account's `OrganizationAccountAccessRole` alone, beside its `assume-test-admin`.
2. An AWS CLI profile in `~/.aws/config`, named `ithildin-shadow`, assumes the role from it, in the same form as test's profile with the shadow account's id. Sign in with `aws login --profile ithildin-owner` before using it.
3. Before each step below, check that `aws sts get-caller-identity --query Account --output text` prints the shadow account, so nothing lands in test's.

Run OpenTofu with the role's short-lived keys in the shell's environment, as test's section says, with `eval "$(aws configure export-credentials --profile <profile> --format env)"`, then `unset AWS_PROFILE` and `export AWS_REGION=us-east-1`, in each terminal tab that runs a step, and end them when done by that section's last step, in every tab that ran the export.

#### Set it up, before the merge that adds it

The order matters. Each step needs the one before it.

1. **Create the account.** Create the shadow account in the organization from the management account, signed in as [Where these steps run](#where-these-steps-run) says, as test's was, then grant `ithildin-owner` the role and add the profile, as [Reach the shadow account](#reach-the-shadow-account) says.
2. **Create the state bucket.** Run `aws s3api create-bucket --bucket <state bucket>` under a name of the owner's choosing, then `printf 'bucket = "%s"\n' <state bucket> > ~/.config/ithildin-runtime/shadow.tfbackend`.
3. **Apply the bootstrap**, from the build's branch.
   1. Run `tofu -chdir=infra/shadow/bootstrap init -backend-config=$HOME/.config/ithildin-runtime/shadow.tfbackend`.
   2. Run `aws iam get-role --role-name AWSServiceRoleForAutoScaling --query Role.Arn --output text`. It answers `NoSuchEntity` in an account that has never held an Auto Scaling group, and the bootstrap then creates the role. Where it prints an ARN, add `-var adopt_autoscaling_role=true` to every `apply` and `plan` of the bootstrap below, so the bootstrap adopts the role rather than fail to create it. Then run `aws iam get-role --role-name AWSServiceRoleForImageBuilder --query Role.Arn --output text` the same way. It answers `NoSuchEntity` in an account where nobody has built an image, and the bootstrap then creates the role. Where it prints an ARN, add `-var adopt_imagebuilder_role=true` to every `apply` and `plan` of the bootstrap below.
   3. From the repository's root, run `ls infra/shadow/bootstrap/moved.tf && tofu -chdir=infra/shadow/bootstrap apply -var state_bucket=<state bucket> -var lake_bucket=<marketlake's bucket>`. From the merge that adds the drift check, every apply and plan of shadow's bootstrap also takes `-var push_destination_arn=<the destination's ARN>`, as [Turn the drift check on](#turn-the-drift-check-on) says. The `ls` in front stops the apply in a checkout from before the bootstrap moved into `infra/modules/bootstrap`, which has no module and so plans destroying every role, the OIDC provider, the state bucket and the alarm topic. Where it prints `No such file or directory`, run it from the repository's root in an up-to-date checkout of `main`. If `main` itself lacks the file, stop, because a revert of the move without `moved.tf` turned around has merged. Answer no to any plan that destroys a resource the change does not mean to remove. Here `<marketlake's bucket>` is the bucket the data worker's `lake_bucket` setting names. The apply prints the apply, deploy and data roles' ARNs, the two boundaries' ARNs and the alarm topic's ARN.
   4. Subscribe an address to the alarm topic and confirm it, by the steps in [Confirm an alarm email subscription](#confirm-an-alarm-email-subscription), with `<region>` `us-east-1`.
   5. Check the account's block on public sharing of machine images, with `aws ec2 get-image-block-public-access-state --query ImageBlockPublicAccessState --output text`. Expect `block-new-sharing`. Where it prints `unblocked`, run `aws ec2 enable-image-block-public-access --image-block-public-access-state block-new-sharing`, and check again after ten minutes, because AWS takes up to that long and reads `unblocked` meanwhile. The block stops a public share of the VM's image. A share with a named account, a copy, an export, a launch template write and a named encryption key are refused only by the test in `infra/modules/vm/tests/vm.tftest.hcl`, because Image Builder distributes under its own role, which no grant here limits.
4. **Apply the bucket**, from the same branch, with `tofu -chdir=infra/shadow/bucket init -backend-config=$HOME/.config/ithildin-runtime/shadow.tfbackend` and then `tofu -chdir=infra/shadow/bucket apply`. Once [Turn paper's promotion job on](#turn-papers-promotion-job-on) has run, every later apply of shadow's bucket adds `-var-file=$HOME/.config/ithildin-runtime/shadow-bucket.tfvars`, which admits paper's promotion role. A plan that removes the statements `LetPapersPromotionList` and `LetPapersPromotionRead` means the file was left out, so answer no.
5. **Write the ping and push addresses.** Create shadow's ntfy topic under a name nobody can guess. Then create shadow's dead-man check on healthchecks.io, in marketlake's project, and write each address as a `SecureString` under `/ithildin/shadow/heartbeat/`, reading it without echoing it, so it stays out of the shell's history.
   1. Name the check `ithildin-shadow-shadow`, and give it the schedule and the grace [Set the dead-man check's schedule](#set-the-dead-man-checks-schedule) gives.
   2. Write the check's description. It names the command to run first, `ithildin status`. It also names the row "Dead-man" in [Alarms on operations](halts-and-drills.md#alarms-on-operations) and the broker's console, and says to read the host's journal for a refused push.
   3. Before adding shadow's integration, note on the project's Integrations page which checks other than `ithildin-shadow-shadow` each integration reaches. Not every check takes every integration: marketlake routes its `vm-stop` check to email only.
   4. Add an ntfy integration that posts to shadow's topic, and give it to this check alone. healthchecks.io's web UI turns a new integration on for every check in the project, and every integration on for a new check. So turn shadow's ntfy integration off on every other check, marketlake's included, and turn every integration but email and shadow's ntfy off on shadow's check. Otherwise one environment's alarm reaches another's topic.
   5. Read the result back on the Integrations page. Shadow's ntfy integration reaches `ithildin-shadow-shadow` alone, the email integration reaches every check, and every other integration reaches the checks the note from sub-step 3 lists.
   6. Run `read -rs address`, then `aws ssm put-parameter --name /ithildin/shadow/heartbeat/push_topic --type SecureString --value "$address"`, then `unset address`. The `read` shows nothing and waits until the address is pasted and Return pressed.
   7. Do the same for the check's ping address under `/ithildin/shadow/heartbeat/dead_man`. Use the check's own address, `https://hc-ping.com/<uuid>`, never the `<ping-key>/<slug>` form, because that form carries the project's ping key, which reaches every check in marketlake's project.
   8. Send the check a failure through the address the VM will read, with `address="$(aws ssm get-parameter --name /ithildin/shadow/heartbeat/dead_man --with-decryption --query Parameter.Value --output text)" && curl -sS -w ' HTTP %{http_code}\n' "$address/fail"; unset address`. Expect it to print `OK HTTP 200`, the check to read down, and the page on shadow's topic and in the inbox, and on no other topic. healthchecks.io answers `OK (not found)` with status 200 for an address that names no check, and records nothing, so any answer but `OK HTTP 200` means the parameter is wrong. Write it again under sub-step 7, adding `--overwrite`, since the parameter now exists, and send the failure again. That shows the parameter names this check and each integration delivers from it. No VM pings the check yet, so a failure is safe here. A running check's delivery is drilled by the row "The push topic", and its firing on a dead VM by the row "Dead-man", instead, because a failure leaves a running check down and silent until its next success ping.
   9. Pause the check in the web UI, and leave its manual resume option off, so the VM's first ping resumes it. A paused check, like one never pinged, pages nothing until that ping, so [Check the dead-man check after shadow's first session](#check-the-dead-man-check-after-shadows-first-session) checks that it reads up by its first scheduled time after that session plus its grace.

   The two names follow the keys of the same names in `runtime/settings.py`, which the VM's provisioning step writes from them. Of the roles in the account, apart from AWS's service-linked roles, only the VM's and the owner's may read them, as sub-step 8 does with the owner's. No role but the owner's may write any parameter under `/ithildin/`.
6. **Create the session-ready route's connection and destination**, by the steps in [Write the session-ready route's address](#write-the-session-ready-routes-address), with `<e>` `shadow`. Keep the destination's ARN for step 8. The route's boundary admits only a destination named `ithildin-shadow-push`.
7. **Write shadow's hard caps blob.** Write `accounts/shadow1/caps.json` in shadow's bucket, where `shadow1` is the account alias `core/accounts.py` gives shadow. The bucket refuses a write or delete of that key to every principal but the owner's role.
   1. The blob is a JSON object with five top-level fields: `"format": 1`, `"account": "shadow1"`, `"limits"`, `"release_needs_blob": false`, and `"holding_causes"`, the list of the six cause words [Say which faults hold the account](#say-which-faults-hold-the-account) gives. Write `release_needs_blob` and `holding_causes` at the top level, beside the other three, never inside `limits`. A blob without the list, or with a list that holds anything but cause words, such as a word with a `-` in it, holds the account on every cause, a quote that ages after the gate included, which the owner's ruling leaves to halt its decision alone on shadow. A misspelt cause word is kept and holds nothing, so the cause it meant does not hold, and neither does any of the six an empty list leaves out. Only the JSON boolean `false` lets the operator's journaled `clear` end a halt on shadow, as the charter allows, and [PR #313](https://github.com/l3a0/ithildin-runtime/pull/313), which closes [#303](https://github.com/l3a0/ithildin-runtime/issues/303), adds the general step on this page as `#### Say who may clear a halt on the account`. A blob without the field, or with any other value such as `"false"` in quotes, reads as set, and every `clear` on shadow then needs the owner's release blob.
   2. `limits` holds every field `parse_caps` in `core/limits.py` reads, and no other: `max_order_qty` and `max_position`, each a JSON object of instruments to decimal strings, `max_gross`, `loss_stop`, `share`, `share_step`, `stress_move`, `stress_low` and `stress_high` as decimal strings, `max_open_orders`, `moc_cutoff` and `stress_max_age_days` as JSON integers, `stress_vintage` as a SHA-256 and `stress_through` as a date. The owner sets each value, because a cap is a capital limit. `share` is a share of the account's value for the session before the decision: the net cap is that value times `share`, divided by `stress_move`, as [Where the limits come from](architecture/05-building-blocks.md#where-the-limits-come-from) says. [Measure a stress move](#measure-a-stress-move) gives the stress fields.
   3. Check the file before writing it, with `uv run python -c 'import sys; from ithildinruntime.core.holding import CAUSES; from ithildinruntime.core.limits import parse_caps, parse_holding_causes as causes, parse_release_needs_blob as needs; d = open(sys.argv[1], "rb").read(); parse_caps(d, "shadow1"); print(needs(d, "shadow1"), causes(d, "shadow1") == frozenset(CAUSES))' <file>`. It prints `False True` for a blob a session can read, a `clear` alone can release, and whose holding causes are exactly the six words, and a halt's reason for any other. `True` in place of the first word means a `clear` needs the owner's release blob, and `False` in place of the second means the list is missing, unread, empty, or holds a word other than the six.
   4. Write it with `aws s3api put-object --bucket ithildin-runtime-shadow --key accounts/shadow1/caps.json --body <file>`, from a file outside the repository.
   5. Read it back with `aws s3 cp s3://ithildin-runtime-shadow/accounts/shadow1/caps.json <copy>`, and run step 3's check on `<copy>`, expecting `False True` again.
8. **Set up the `shadow` GitHub environment.** Run `scripts/setup-repo.sh l3a0/ithildin-runtime`, which creates the `shadow` GitHub environment, limited to `main` with no reviewer, as `test` is. The script also makes paper's `paper-vm` environment, limited to `main` with no reviewer. Step 5 of [Add paper's VM change role and the paper-vm environment](#add-papers-vm-change-role-and-the-paper-vm-environment) has a table of what any stop means. It comes after the `shadow` environment exists, so set shadow's secrets either way. Then set the environment's five secrets, each with `gh secret set <name> --env shadow --repo l3a0/ithildin-runtime`, which asks for its value, so none enters the shell's history. No tracked file names the shadow account.

   **Table:** The `shadow` environment's secrets, and where each value comes from

   | Secret | Value | Read by |
   | --- | --- | --- |
   | `AWS_SHADOW_APPLY_ROLE_ARN` | `tofu -chdir=infra/shadow/bootstrap output -raw apply_role_arn` | `infra.yml`'s `tofu apply (shadow)` job |
   | `TF_STATE_BUCKET_SHADOW` | The state bucket's name from step 2 | the same job |
   | `AWS_SHADOW_DEPLOY_ROLE_ARN` | `tofu -chdir=infra/shadow/bootstrap output -raw deploy_role_arn` | `publish.yml`'s `deploy` job |
   | `SHADOW_PUSH_DESTINATION_ARN` | The destination's ARN from step 6 | `infra.yml`'s `tofu apply (shadow)` job, for the session-ready check in `infra/shadow` |
   | `SHADOW_LAKE_BUCKET` | marketlake's bucket, the one step 3 passes as `lake_bucket` | the same job, which writes it into the VM's `/etc/ithildin/provision.toml` |

9. **Apply the routes**, from the same branch, with `tofu -chdir=infra/shadow init -backend-config=$HOME/.config/ithildin-runtime/shadow.tfbackend` and then `tofu -chdir=infra/shadow apply`. Once `infra/shadow` holds the VM group, every `plan` or `apply` of it from the laptop also takes three values, as the shadow apply job passes them: `-var host_commit=$(git log -1 --format=%H -- host/ithildin_host.py host/ithildin_provision.py host/shadow/)`, `-var lake_bucket=<marketlake's bucket>` and `-var push_destination_arn=<the destination's ARN>`. Any other `host_commit` changes the start-up data, so the plan shows a new launch template version.
10. **Grant the data worker the lake.** Put the data role's ARN, from `tofu -chdir=infra/shadow/bootstrap output -raw data_role_arn`, under `shadow` in marketlake's `RUNTIME_READERS` secret and in its `live.tfvars`, and apply marketlake's `infra/live/` from the laptop, as [l3a0/marketlake#1051](https://github.com/l3a0/marketlake/issues/1051) lays out. Until then every download the data worker makes is refused and every decision halts.

Two checks follow the merge.

1. The merge's own `Infra` run is the apply role's first real plan of shadow, because step 9 ran as the owner's role. Check that its `tofu apply (shadow)` job ends with no changes to apply. A grant the apply role lacks fails that run with AWS's "access denied" naming the action. The fix is to add the grant in `infra/modules/bootstrap/roles.tf`, merge it, re-apply the bootstrap from `main` as step 3 says, and re-run the workflow with `gh workflow run infra.yml --repo l3a0/ithildin-runtime --ref main`. A resource the failed run created stays in the state marked for replacement, which the apply role cannot delete, so first run `tofu -chdir=infra/shadow untaint <address>` from the laptop for each one, after step 9's `init`.
2. In a checkout of `main`, run step 3's and step 4's `init`, then `plan` for each of `infra/shadow/bootstrap` and `infra/shadow/bucket` with the same variables, and expect no changes. Both were applied from the build's branch, and no workflow compares either with what merged.

After every apply of the bootstrap, check that the alarm topic still has its confirmed subscription, as test's section says.

#### Open shadow's account

Shadow trades through the simulated broker, whose account the platform never opens on its own. Until a person opens it, every shadow decision halts on a journal with no opening, and the halt names the command below. Run these steps once, after the merge of [#207](https://github.com/l3a0/ithildin-runtime/issues/207)'s pull request and before shadow's next session, in this order.

1. **Re-apply the bootstrap from `main`.** That merge gives execution's role create and read on `sim/shadow1/*`, which no workflow applies. In a checkout of `main`, run step 3's `init` and `apply` of shadow's [Set it up, before the merge that adds it](#set-it-up-before-the-merge-that-adds-it-1), as [Change a role's grant or the bucket's settings](#change-a-roles-grant-or-the-buckets-settings) says. Without the grant every call of the simulated broker is refused, and every decision halts.
2. **Check the hard caps blob.** Read `accounts/shadow1/caps.json` back and run step 7's check on the copy, expecting `False True`. Its dollar limits, `max_gross` and each `max_position`, are set for an account of 100,000 US dollars, the cash paper's account will hold, so a strategy sizes the same on both. A cap the owner has changed since needs the opening's cash to match it.
3. **Open the account** with `uv run --locked --extra ithildin ithildin account open --account shadow1 --cash 100000`. Expect `shadow1 is open with 100000 of cash, in its journal's entry 1 and its simulated broker's call 1`.
4. **Check the first session.** After it, `ithildin status --account shadow1` shows recover, send and the read after the close with results and no halt that shadow builds no broker, and the journal holds the session's orders.

#### Drill shadow's budget alarm

Run this once, once the month's spend has passed 0.01 US dollars, and record the result on [#332](https://github.com/l3a0/ithildin-runtime/issues/332), as [How a drill counts toward a gate](halts-and-drills.md#how-a-drill-counts-toward-a-gate) says. Follow [Drill the budget alarm](#drill-the-budget-alarm) with four changes: the budget is `ithildin-shadow-monthly` in the shadow account, the `init` and the `apply` are step 3's, check for `moved.tf` included, with step 3's variables and `-var budget_limit=0.01`, the limit put back reads 75, which AWS prints as `75.0`, and the drift check's page names `/ithildin/shadow/drift` and comes by push as well as by email. AWS Budgets emails on actual spend once a month, so the drill leaves the alarm unable to email for the rest of that month. The record names no address, account id, ARN or queue URL.

#### Drill shadow's rollback

Run this once, after the merge that adds `infra/shadow` and before the pull request under [#323](https://github.com/l3a0/ithildin-runtime/issues/323) that adds shadow's VM group merges, which starts shadow's sessions, and record the result on [#323](https://github.com/l3a0/ithildin-runtime/issues/323).

1. Merge a pull request that changes how long shadow's queues keep a message from 86400 to 86401 seconds, in `infra/shadow/main.tf`'s `message_retention_seconds` and the 86400 that `infra/shadow/tests/shadow.tftest.hcl` pins. It changes nothing under `src/`.
2. Check that the merge's `Infra` run ran its `tofu apply (shadow)` job and that its summary lists an `update` of `module.routes.aws_sqs_queue.this[…]`, then read `aws sqs get-queue-attributes --queue-url $(aws sqs get-queue-url --queue-name ithildin-shadow-data --query QueueUrl --output text) --attribute-names MessageRetentionPeriod` and expect 86401.
3. Merge the revert of that pull request, and expect step 2's job to have run again and its read to show 86400.
4. Check that the job's guard refuses a plan that removes a rule. In a checkout of `main`, after step 9's `init`, delete one rule from `infra/shadow/routes.json`, run `tofu -chdir=infra/shadow plan -out=<plan file>` and then `tofu -chdir=infra/shadow show -json <plan file> | python3 infra/ci/refuse_route_deletes.py --environment shadow`, and expect exit 1 with the guard's message. Restore the file with `git checkout -- infra/shadow/routes.json`, run `uv run python -m tests.support.environment_routes_file`, plan and pipe again, and expect "the plan deletes, replaces and disables no queue, rule, target or queue policy".
5. Check the backstop. The apply role trusts only GitHub's token, so ask IAM's policy simulator as the owner's role: `aws iam simulate-principal-policy --policy-source-arn $(tofu -chdir=infra/shadow/bootstrap output -raw apply_role_arn) --action-names events:DeleteRule events:RemoveTargets events:DisableRule sqs:DeleteQueue --resource-arns <a rule's ARN> <a queue's ARN> --query 'EvaluationResults[].[EvalActionName,EvalDecision]' --output text`, with the ARNs from `aws events list-rules --name-prefix ithildin-shadow-data` and `aws sqs get-queue-attributes --queue-url <the data queue's URL> --attribute-names QueueArn`, and expect `explicitDeny` for each.

#### Drill the VM group's rollback

Run this once, as the first step after the pull request that adds shadow's VM group merges, between sessions, and record the result on [#323](https://github.com/l3a0/ithildin-runtime/issues/323). It drills the one rollback of the VM group the apply role can carry out, which [Roll back a bad apply on shadow](#roll-back-a-bad-apply-on-shadow) gives. The merges are the owner's.

1. Merge a pull request that sets `vm_capacity` in `infra/shadow/vm.tf` to `0`, and the `capacity` that `infra/modules/vm/tests/vm.tftest.hcl` plans with, which `tests/test_shadow_vm.py` holds equal to it. It changes nothing else.
2. Check that the merge's `Infra` run ran its `tofu apply (shadow)` job and passed, and read `aws autoscaling describe-auto-scaling-groups --auto-scaling-group-names ithildin-shadow-vm --query 'AutoScalingGroups[0].[DesiredCapacity,length(Instances)]' --output text`, with the shadow account's keys exported as [Reach the shadow account](#reach-the-shadow-account) says. Expect `0` and, once the VM has terminated, `0`.
3. Merge the revert of that pull request. Expect its `Roll the VM out` step, and `Finish rolling the VM out` where the wait runs past the first step's leg, to wait for the new VM and pass, and step 2's read to show `1` and `1`.
4. Record both runs on [#323](https://github.com/l3a0/ithildin-runtime/issues/323), naming the runs and no account, before the first session.

#### Drill shadow's first baked image

Run this once, as the first step after the pull request that bakes shadow's VM image merges, and record the result on [#455](https://github.com/l3a0/ithildin-runtime/issues/455). It measures the first build and checks that an apply with no change to the image's inputs builds nothing and deletes nothing.

1. Check that the merge's `Infra` run ran its `tofu apply (shadow)` job and passed, and that its summary lists a `create` of `module.vm.aws_imagebuilder_image.vm[…]`. Its rollout step waits for the refresh to bring a VM into service on the new image. A build near its 45-minute wait leaves little of the job's one-hour credentials, so the job renews them before the rollout. Where the rollout still fails, clear it as [Clear a failed VM rollout](#clear-a-failed-vm-rollout) says.
2. Reach the shadow account, as [Reach the shadow account](#reach-the-shadow-account) says, and read when the build started and when its image was made, with the three commands below.
   1. The first lists each build's name with its date, and the newest is this build's.
   2. The second, given that name as `<arn>`, lists each of its builds' start and status, and the newest `AVAILABLE` one is this build.
   3. The third lists shadow's images, oldest first, each with its own time and its key, and the last is this build's.

   ```bash
   aws imagebuilder list-images --owner Self --query 'imageVersionList[].[dateCreated,arn]' --output text
   aws imagebuilder list-image-build-versions --image-version-arn <arn> --query 'imageSummaryList[].[dateCreated,state.status]' --output text
   aws ec2 describe-images --owners self --filters Name=tag:ithildin:environment,Values=shadow --query 'sort_by(Images,&CreationDate)[].[CreationDate,Tags[?Key==`ithildin:image-key`]|[0].Value]' --output text
   ```

   The build's time runs from the build's start to the image's own time, and leaves out the rollout that follows in the same job. Where it is past 40 minutes, the estimate in [Where the VM's image comes from](architecture/07-deployment.md#where-the-vms-image-comes-from) is wrong, so say so on the issue.
3. Re-apply `main` with `gh workflow run infra.yml --repo l3a0/ithildin-runtime --ref main`. The plan finds the image by its key, so its `tofu apply (shadow)` summary lists a `forget` of each of the build's five records, `module.vm.aws_imagebuilder_infrastructure_configuration.vm[…]`, `module.vm.aws_imagebuilder_component.vm[…]`, `module.vm.aws_imagebuilder_image_recipe.vm[…]`, `module.vm.aws_imagebuilder_distribution_configuration.vm[…]` and `module.vm.aws_imagebuilder_image.vm[…]`, and nothing else. A forget drops a record from OpenTofu's state and deletes nothing in AWS. Expect no `create`, `update`, `replace` or `delete` row.
4. Re-apply `main` once more the same way, and expect its summary to read "No changes.".
5. Record the three runs and the build's time on [#455](https://github.com/l3a0/ithildin-runtime/issues/455), naming the runs and no account.

#### Check the dead-man check after shadow's first session

Shadow's setup leaves `ithildin-shadow-shadow` paused on healthchecks.io, and the VM's first ping resumes it. So once the merge that adds shadow's VM group has run its first session, check the check by hand.

1. Wait until the check's first scheduled time after that session, by `0,20,40 10,11,12,13,14,15 * * 1-5` in `America/New_York`, plus its grace of 16 minutes, which `HEARTBEAT_GRACE` in `runtime/supervisor/deadline.py` sets.
2. Expect the check to read up on healthchecks.io.
3. Where it still reads paused or new, no ping reached it, so handle it as the row "Dead-man" in [Alarms on operations](halts-and-drills.md#alarms-on-operations) says.

#### Re-run a failed apply on shadow

A re-run of a `tofu apply (shadow)` job applies its own push's commit, so every run, a re-run included, reads `main`'s head first and refuses where that head changed infrastructure since its commit, on the paths a push run watches.

1. **Pick the job.** Re-run only the `tofu apply (shadow)` job that failed, was cancelled or was skipped, of the newest push to `main` that started an `Infra` run, never an older one's. A skipped apply follows a failed `fmt` or `validate` job, and "Re-run failed jobs" re-runs that job and the apply after it. A push that changes nothing under `infra/`, `host/`, `.ubuntu-version` or `infra.yml` starts no `Infra` run, and every file the apply reads lies under those, so that job applies what `main` holds. Where a newer push that started an `Infra` run has reached `main` since, re-run nothing older, because that push's own apply, once it passes, replaces it. Where that push's apply passed, re-run nothing.
2. **Re-run it** with "Re-run failed jobs" on the run's page, rather than dispatch a new run, because the deploy reads only the push's own run.
3. **Read the same push's `deploy` job**, in its `Publish` run, once the re-run apply passes. Where it failed, as it does as soon as it reads a failed apply, re-run it with "Re-run failed jobs" while that push's commit is still `main`'s head. Where it is still waiting or has passed, it read the re-run apply and needs nothing. Where a newer push has reached `main`, that push's own deploy replaced this one, so nothing needs a re-run.

#### Clear a failed VM rollout

The shadow apply job's rollout, its `Roll the VM out` step or the `Finish rolling the VM out` step that carries a long wait on, fails every later shadow apply, and the deploy that waits on it, until the group runs the template's newest version with a VM in service. That holds whether the rollout failed, rolled back, timed out or never started. Where it never started although no change failed, because a job stopped after its apply made the template's newest version and before a refresh to it began, such as at `Renew the credentials for the rollout` or on a rollout call the bootstrap did not yet grant, step 2's revert takes off a change that works, so merge it again once the revert's rollout passes, and [#465](https://github.com/l3a0/ithildin-runtime/issues/465) tracks a route that keeps it.

1. Find why the VM failed. `aws autoscaling describe-scaling-activities --profile ithildin-shadow --region us-east-1 --auto-scaling-group-name ithildin-shadow-vm` names each instance the group launched and ended. `aws ec2 get-console-output --profile ithildin-shadow --region us-east-1 --instance-id <instance> --output text | grep -E 'ithildin-(start|provision):'` prints an ended instance's start-up lines, the failing line's number among them, or the reason a step gives, such as step 2's "the image lacks docker or gh", and the same command with `--latest` reads one still running, such as a VM held in `Pending:Wait`. A start-up that fails after fetching the provisioning script ends its VM within minutes, so read it soon, because how long AWS keeps an ended instance's output has not been measured. A VM that stays in `Pending:Wait` for about an hour, until the hook's heartbeat ends it, failed before that fetch, or its abandon was refused or never answered, or a provisioning unit, such as the hook's check of the release, failed after its start-up data passed. Outside a refresh, such as a raise of `vm_capacity` from 0 to 1, a start-up that keeps failing keeps the group launching and ending a VM every few minutes until an apply changes the group, by a fix or by setting `vm_capacity` to `0` as [Roll back a bad apply on shadow](#roll-back-a-bad-apply-on-shadow) says. That apply waits for the earlier apply's wait to end.
2. Merge a fix, or a revert of the change that failed. Its apply makes a newer template version and refreshes the VM to it, and its own `Publish` run deploys.
3. Re-run no earlier push's `tofu apply (shadow)` job, as [Re-run a failed apply on shadow](#re-run-a-failed-apply-on-shadow) says. Here a re-run would refresh the VM back to the older start-up data.

#### Clear a failed build of the VM's image

An apply that moves Canonical's image, the archive's snapshot, `gh` or a script of the image's build builds a new image first, as [Where the VM's image comes from](architecture/07-deployment.md#where-the-vms-image-comes-from) says. A build that fails, or runs past 45 minutes, fails the job's `Apply` step, before the VM's launch template changes, so the VM keeps running on its earlier image. The job's log names `module.vm.aws_imagebuilder_image.vm[0]` in its error, or another `module.vm.aws_imagebuilder_*` record where the apply stopped before its build began, since the summary is the plan's and says only that the apply would create it. Every later shadow apply builds again until one succeeds.

1. **Reach the shadow account**, as [Reach the shadow account](#reach-the-shadow-account) says.
2. **Read the build's state.** Run `aws imagebuilder list-images --owner Self --query 'imageVersionList[].[dateCreated,arn]' --output text` to list the builds' names with their dates, then `aws imagebuilder list-image-build-versions --image-version-arn <arn> --query 'imageSummaryList[].[dateCreated,arn,state.status,state.reason]' --output text` for the newest, which prints each of its builds with its own ARN. The build's log is in CloudWatch Logs, in the log group `/aws/imagebuilder/<the build's name>`.
3. **Act on what it says.**
   1. Any status but `AVAILABLE`, `FAILED` or `CANCELLED`, such as `BUILDING`, `TESTING` or `DISTRIBUTING`: the build outlasted the apply's wait and goes on. Wait for `AVAILABLE`, then re-run the failed apply, as the paragraph after this list says. Its plan finds the image by its key, builds nothing, and rolls the VM out to it.
   2. `FAILED`, with the archive or GitHub answering an error in the log, or `CANCELLED`: the outside service failed during the build, or someone stopped it. Re-run the job the same way once the service answers, and the apply builds again.
   3. `FAILED` at the check, or at a SHA-256 that differs: the change itself is wrong. Merge a fix. A revert's plan finds the earlier image by its key and builds nothing, but it leaves the failed build's records behind, as the last paragraph of this step says.
   4. An apply that fails with AWS's "access denied" names a grant the apply role or the build's role lacks. So does a `FAILED` build whose reason or log names a denied call, or says the build's instance never reached Systems Manager, as when the build's role lacks Systems Manager's grant. Change the grant in `infra/modules/bootstrap/roles.tf`, as [Change a role's grant or the bucket's settings](#change-a-roles-grant-or-the-buckets-settings) says. The merge of that change runs its own apply, which fails the same way before the owner applies the bootstrap. Once the owner has applied it from `main`, re-run the failed apply, as the paragraph after this list says.
   5. `AVAILABLE` for a build that started after the failed job did: the image exists, so re-run the failed apply, which finds it by its key and builds nothing. Where no build started after the failed job did, the apply stopped before its build began, so re-run it once, as the paragraph after this list says, first clearing the lock a cancelled job leaves, as [Clear a lock a failed apply leaves on shadow](#clear-a-lock-a-failed-apply-leaves-on-shadow) says. Where the re-run fails before its build again, "access denied" is case 4, "already exists" is the last paragraph of this step where a build of that name exists, and [#466](https://github.com/l3a0/ithildin-runtime/issues/466) covers every other error, records an apply left with no build, and a quota on Image Builder's records.

   Re-run the failed apply as [Re-run a failed apply on shadow](#re-run-a-failed-apply-on-shadow) says. In case 4 the push to re-run is the grant's merge, unless a newer push that started an `Infra` run has reached `main` since. Where that push's apply started after the cause was cleared, it builds on its own, so re-run nothing.

   In cases 1, 2 and 4 the cause lay outside the change, so re-run rather than revert, and case 5 re-runs once. In case 3, prefer a fix to a revert. A revert forgets the failed build's records without deleting them, so a later merge of the same inputs fails with Image Builder's "already exists" until the owner deletes them by hand from the owner's role. The same steps clear the records of an image the owner deregistered, before its inputs can merge again. Each record is named `ithildin-shadow-vm-<key>`.
   1. List every build of that name. Step 2's second command, given the ARN its first command lists for that name, newest or not, prints each build's ARN, which ends in its build number, such as `/1`. Every apply that built again left one more. Where no build of that name exists, [#466](https://github.com/l3a0/ithildin-runtime/issues/466) covers finding its records.
   2. Read the other four records' ARNs from any one build, with `aws imagebuilder get-image --image-build-version-arn <a build's ARN> --query 'image.[imageRecipe.arn,imageRecipe.components[0].componentArn,infrastructureConfiguration.arn,distributionConfiguration.arn]' --output text`. They print in the order of sub-steps 4 to 7.
   3. Delete every build, one at a time, with `aws imagebuilder delete-image --image-build-version-arn <a build's ARN>`. The records below are in use until every build is gone.
   4. Delete the recipe, with `aws imagebuilder delete-image-recipe --image-recipe-arn <arn>`.
   5. Delete the component, with `aws imagebuilder delete-component --component-build-version-arn <arn>`, an ARN that ends in its build number too.
   6. Delete the build settings, with `aws imagebuilder delete-infrastructure-configuration --infrastructure-configuration-arn <arn>`.
   7. Delete the distribution, with `aws imagebuilder delete-distribution-configuration --distribution-configuration-arn <arn>`.
   8. Where an apply failed with "already exists", re-run it, as [Re-run a failed apply on shadow](#re-run-a-failed-apply-on-shadow) says.

A failed build leaves Image Builder's record of it and no image. The apply role deletes neither, and neither costs anything. A failed build's records stay in OpenTofu's state, so a later apply that moves only the machine type or a tag changes them in place, which the apply role may do.

#### Change a role's grant or the bucket's settings

Every shadow role but the session-ready check's two lives in the bootstrap, so a change to a grant waits for the owner's apply. Merge the change, then run step 3's `init` and `apply` again from `main`, saving and checking the plan before the apply, as [Check a plan before an apply](#check-a-plan-before-an-apply) says. The merge's own `tofu apply (shadow)` job runs under the old grants, so where it failed for want of the new grant, clear it once the laptop's apply finishes, as the deploy table's row for a failed apply in [When a deploy to shadow fails](#when-a-deploy-to-shadow-fails) says. Shadow's and paper's bootstraps both call `infra/modules/bootstrap`, so once paper's account exists, a change there reaches paper only when paper's bootstrap is applied again from `main` too. Every such `apply` runs step 3's check for `moved.tf` first. The first apply that holds Auto Scaling's service-linked role, and the first that holds EC2 Image Builder's, runs step 3's sub-step 2 first, on an account set up before the role was added too. Change the bucket the same way, with step 4's. Shadow's and paper's buckets both call `infra/modules/bucket`, so once paper's bucket exists, a change there reaches paper only when `infra/paper/bucket` is applied again from `main` too. [Change a role's grant or the bucket's settings on paper](#change-a-roles-grant-or-the-buckets-settings-on-paper) gives paper's commands. A component that starts a read or a write no grant allows halts on shadow until shadow's apply, which costs a shadow session and no money.

#### Grant monitoring the replay's reads

The comparison with a replay of the same day copies the account's caps blob and the release blobs a clear names into its own folder, as [How a decision is replayed](architecture/06-runtime.md#how-a-decision-is-replayed) says. Shadow's and paper's bootstraps both grant those reads. Monitoring's role reads those two keys only once the bootstrap is applied from the merge that grants them. Until then each read of the caps blob is refused, so each shadow decision the comparison replays reads as not compared, pages once per session, and holds that digest from paper. Nothing halts, and no order changes.

Run these steps once, after that merge and before shadow's next session.

1. In a checkout of `main`, export the shadow role's keys as [Reach the shadow account](#reach-the-shadow-account) says, with `eval "$(aws configure export-credentials --profile ithildin-shadow --format env)"`, then `unset AWS_PROFILE` and `export AWS_REGION=us-east-1`. Check that `aws sts get-caller-identity --query Account --output text` prints the shadow account.
2. Run step 3's `init` and `apply` of shadow's [Set it up, before the merge that adds it](#set-it-up-before-the-merge-that-adds-it-1), as [Change a role's grant or the bucket's settings](#change-a-roles-grant-or-the-buckets-settings) says. Expect the plan to change only the monitoring role's policy, by the statement `ReadTheCapsAndReleases` that `infra/modules/bootstrap/roles.tf` adds. Where the bootstrap has not been applied since it moved into that module, the plan also lists the moves `moved.tf` names, which change no resource. A plan that changes anything else stops the step at step 2 of [Check a plan before an apply](#check-a-plan-before-an-apply), with nothing applied. Find which merge the other change comes from.
3. After shadow's next session, expect no page that a decision is not compared because the replay could not read the caps blob or a release blob.

Paper's comparison needs the same reads, and so does its daily report, because the report works out the book, which halts on an `outside_fill` whose owner's record it cannot read. [PR #876](https://github.com/l3a0/ithildin-runtime/pull/876) gives paper the grant. So apply paper's bootstrap once, after that pull request merges and before the first `ithildin fill confirm` on paper, as [Change a role's grant or the bucket's settings on paper](#change-a-roles-grant-or-the-buckets-settings-on-paper) says. Expect the plan to change only monitoring's policy on paper, by that one statement. Until the apply, the report on a day whose journal holds an unmatched entry or a fill in dispute a `clear` released, or an `outside_fill`, gives no account value, worst loss, fall, position past its window or closed result, cannot say what a broker's own trade left to close while that close is open, and pages for each missing figure. Each decision the comparison replays reads as not compared too. Trading does not change.

#### Clear a lock a failed apply leaves on shadow

1. Check in [the Infra workflow's runs](https://github.com/l3a0/ithildin-runtime/actions/workflows/infra.yml) that no `tofu apply (shadow)` job is still running.
2. Find the lock's id. A cancelled apply prints none, so take it from the next run's `Plan` error after its five-minute wait, or read the lock file with `aws s3 cp s3://<state bucket>/shadow/terraform.tfstate.tflock -`, whose `Who` field says whether a laptop's plan, such as a drill's, holds it rather than a run. Then run step 9's `init` and `tofu -chdir=infra/shadow force-unlock <lock id>`.
3. Where the job's plan summary lists a create of `module.vm.aws_imagebuilder_image.vm[…]`, it may have been building the VM's image in its `Apply` step, so first act on the build as [Clear a failed build of the VM's image](#clear-a-failed-build-of-the-vms-image) says. Then re-run the failed apply as [Re-run a failed apply on shadow](#re-run-a-failed-apply-on-shadow) says.

#### Roll back a bad apply on shadow

- **`infra/shadow`:** revert the merge that changed it, in a pull request, and the revert's merge applies the earlier configuration. Rules only grow, as [Environment rule 10](architecture/07-deployment.md#environment-rule-10-how-an-environments-infrastructure-is-applied) says. So a revert that drops a rule or a queue from `infra/shadow/routes.json` stops at the job's step `Refuse a plan that removes or disables a queue, rule, target or queue policy`, before the apply, with the message "the plan deletes, replaces or disables a queue, rule, target or queue policy". The apply role is refused deleting a queue, a rule or a target too, as a backstop, while only the guard stops a queue policy's removal. So in the revert's pull request, restore `infra/shadow/routes.json` from the commit the revert undoes, and `infra/paper/routes.json` too where that commit holds it, because one table writes both files and the revert drops the rule from both. Use `git checkout <that commit> -- <each file>`, then run `uv run python -m tests.support.environment_routes_file`, which keeps every rule each file holds and adds any the reverted table needs. A revert that crosses the merge of [PR #361](https://github.com/l3a0/ithildin-runtime/pull/361), which made routes match the end of a key, is not the rollback for it, because it never applies. Restoring the routes file across [PR #365](https://github.com/l3a0/ithildin-runtime/pull/365), which deleted the 30 wildcard rules, fails the same way, because the generator since then reads only rules that match by suffix, so revert that pull request whole instead. A plain revert passes its pull request's checks, then drops the rules that match by ending, so the guard stops its apply on `main` and every shadow apply after it until a fix forward. A revert that keeps those rules fails CI, because the generator before that merge reads only rules that match by wildcard. Roll the release back by a pin to an earlier digest instead, as item 2 of [Roll shadow back](#roll-shadow-back) says, and fix the routes forward in a new pull request.
- **Shadow's VM:** a bad launch template, or a bad change to `host/`, `.ubuntu-version` or the VM image's pins in `infra/modules/vm/vm_image.tf`, rolls back by a revert merged as a pull request, whose apply makes a new template version and refreshes the VM to it. A revert of a pin's move finds the earlier image by its key, so it builds nothing, as long as that image is still registered. A revert of a move whose build failed finds the earlier image by its key the same way and builds nothing, and merging the same inputs again later fails with Image Builder's "already exists" until the owner deletes the records that build left, as [Clear a failed build of the VM's image](#clear-a-failed-build-of-the-vms-image) says. A revert of the pull request that baked the image deletes none of the build's records, because OpenTofu forgets each rather than deleting it, and its VM launches Canonical's image again only while the grant [#457](https://github.com/l3a0/ithildin-runtime/issues/457) removes is still in place. A revert of the pull request that added the VM group is no rollback. It removes the session-ready check and the step that refuses the VM's deletes, and its job stops at `Refuse a plan that removes or disables a queue, rule, target or queue policy` before it applies anything. Retiring the VM is a change made forward, which carries its own steps, as the bullet on `infra/shadow/bootstrap` and `infra/shadow/bucket` says. The job's step `Read what the plan does to the VM` refuses any plan that deletes, replaces or forgets the VM's network, template or group, and its error names each address it refuses, one to a line. It refuses a forget because the old resource keeps running outside the state, beside a new one where the plan also creates it. A missing or mistyped `moved` block plans a delete, a `removed` block plans a forget, and so does `lifecycle { destroy = false }` on a resource the plan would delete or replace. A change to a setting AWS cannot change in place plans a replacement, as does a change on AWS's side, such as the zones that offer the VM's machine. Revert the change behind it. Where no change in the repository is behind it, or the owner means it, the owner deletes in AWS, between sessions, every address the error names, makes nothing by hand, and never uses `tofu state rm`, which leaves the live resource running outside the state. Where the error names the launch template, the subnet, the security group, the internet gateway or the VPC, the owner deletes the group first, with `aws autoscaling delete-auto-scaling-group --profile ithildin-shadow --region us-east-1 --auto-scaling-group-name ithildin-shadow-vm --force-delete`, which ends its VM, and waits until `aws autoscaling describe-auto-scaling-groups --profile ithildin-shadow --region us-east-1 --auto-scaling-group-names ithildin-shadow-vm` lists no group. Each other address's AWS id comes from `tofu -chdir=infra/shadow state show '<address>'`, run from the laptop after the `init` that step 9 of shadow's [Set it up, before the merge that adds it](#set-it-up-before-the-merge-that-adds-it-1) runs. An apply never changes the template a group that exists names, and EC2 refuses to delete the subnet, the security group or the internet gateway while a VM uses them. The rest go in the order EC2 allows: the route table association and the S3 endpoint, then the route table, the security group, the subnet, the internet gateway once detached, and the VPC. Once AWS no longer lists what was deleted, re-run the stopped job as [Re-run a failed apply on shadow](#re-run-a-failed-apply-on-shadow) says. Its plan creates again each deleted resource the configuration still declares, and where that includes the group, its rollout waits for the new VM to come into service. Where `vm_capacity` is 0, the group comes back with no VM, and the rollout waits for none. Until the new VM is in service, the session-ready check and the dead-man check page at their times, as they do while the capacity is 0, and both are expected. Until the change behind the refusal is reverted or the owner deletes what the error names, every shadow apply stops at `Read what the plan does to the VM`, a revert of another change included. The change that moved shadow's VM into `infra/modules/vm` is not rolled back by a plain revert, which would plan destroying the VM's resources inside the module and making them again at shadow's root. Its revert carries `infra/shadow/vm.tf`'s `moved` blocks turned around, `from` the module's address `to` the root's. It sets `GROUP` and `TEMPLATE` in `infra/ci/vm_rollout.py` back to the root's addresses and keeps that file's refusal by kind. Before it merges, plan it from the laptop on its branch with the three values step 9 of shadow's [Set it up, before the merge that adds it](#set-it-up-before-the-merge-that-adds-it-1) lists, and expect the VM's moves and `0 to add, 0 to change, 0 to destroy`. To take the VM down, merge, between sessions because nothing replaces the VM until the capacity is back, a pull request that sets `vm_capacity` in `infra/shadow/vm.tf`, and the `capacity` that `infra/modules/vm/tests/vm.tftest.hcl` plans with, to `0`, whose apply leaves the group with no VM, and set it back to `1` the same way, whose apply waits for the new VM to come into service. While the capacity is 0, the session-ready check pages each weekday at its due time and the dead-man check pages at its own, as the rows "A session-ready check's report is late" and "Dead-man" in [Alarms on operations](halts-and-drills.md#alarms-on-operations) say, and both are expected. [Drill the VM group's rollback](#drill-the-vm-groups-rollback) runs this route once. Removing the group, its network, its launch template or the session-ready check, and deregistering an old image of the VM, is the owner's, from the owner's role, by hand, and removing one for good waits for the change that stops declaring it, as the bullet on `infra/shadow/bootstrap` and `infra/shadow/bucket` says. Deregistering an image ends the rollback to it, because a revert to its inputs then fails with Image Builder's "already exists" until the owner deletes that image's records, as [Clear a failed build of the VM's image](#clear-a-failed-build-of-the-vms-image) says.
- **`infra/shadow/bootstrap` and `infra/shadow/bucket`:** revert the bad change in a pull request, and once it merges, run that configuration's `init` and `apply` again from `main`, from the laptop, the bootstrap's with its check for `moved.tf`, saving and checking the plan as [Check a plan before an apply](#check-a-plan-before-an-apply) says, and stopping at its step 2 on a destroy the revert does not mean. Where the change created a protected store, the revert detaches it instead of destroying it, as [Roll a change to a protected store back and forward](#roll-a-change-to-a-protected-store-back-and-forward) says. A revert that removes the restart switches waits for the VMs first, as [Before the merge that adds the switches](#before-the-merge-that-adds-the-switches) says. After one that puts back a switch, or the VM role's read of it, start what stayed halted or down, as [When a switch cannot be read](#when-a-switch-cannot-be-read) says. Two changes are never reverted this way: the apply role's grants on the VM and the session-ready check, and the managed policy that holds its VM grants. Putting the VM grants back inline fails the apply with `LimitExceeded`, because one inline policy cannot hold them under IAM's 10,240-character limit. Taking the grants out breaks every shadow plan while `infra/shadow` still declares the VM group, its network, its launch template or the session-ready check, because refreshing them needs those grants. So the grants come out only by a change made forward, after a change that retires those resources has merged and its apply has passed. That change carries its own steps, written with it, because the bullet on shadow's VM covers only the VM's resources, and the change needs more:
  1. Shadow's apply job refuses it first at `Refuse a plan that removes or disables a queue, rule, target or queue policy`, which names the session-ready check's rule, target, queue and queue policy, and then at `Read what the plan does to the VM`.
  2. The owner deletes by hand every address both errors name, and the session-ready check's schedule, schedule group, alarms and roles, because the route guard refuses the plan and the apply role deletes none of the rest.
  3. The change keeps `Read what the plan does to the VM` and its refusal, and takes `Roll the VM out`, `Finish rolling the VM out` and the two steps that renew the credentials for them out of the job, because `Roll the VM out` reads the `vm` output it removes, and `Finish rolling the VM out` reads that step's outputs, and the two renewals serve only those steps.

  Deleting the resources before that change merges lets the next apply create them again. A revert of the change that moved shadow's bootstrap into `infra/modules/bootstrap` plans destroying every resource it holds, because the state names them inside the module. So that revert also carries `infra/shadow/bootstrap/moved.tf` with each block turned around, `from` the module's address `to` the root's, and its plan must list every resource as moved and none added, changed or destroyed before anyone applies it. A revert of a change under `infra/modules/bootstrap` reaches every bootstrap that calls the module, so it is applied from `main` to paper's bootstrap too once paper's account exists, and each plan stops on a destroy the revert does not mean. A revert of a change under `infra/modules/bucket` reaches paper's bucket the same way, so it is applied from `main` to `infra/paper/bucket` too once paper's bucket exists. [Change a role's grant or the bucket's settings on paper](#change-a-roles-grant-or-the-buckets-settings-on-paper) gives paper's commands. Once paper's account exists, a rollback of the move itself keeps `infra/paper/bootstrap` and the module, so paper's resources keep a configuration. The revert's own `Infra` run happens under the bad bootstrap, so the rollback is done once a `tofu apply (shadow)` job of `main` that started after the laptop's apply passes. Where the newest push's job did not pass, clear it as the deploy table's row for a failed apply in [When a deploy to shadow fails](#when-a-deploy-to-shadow-fails) says, whose re-run, or the fix it merges, starts after the laptop's apply. Where it passed but started before the laptop's apply, dispatch one with `gh workflow run infra.yml --repo l3a0/ithildin-runtime --ref main`, and where that one fails, dispatch again once its cause is cleared.

#### Delete shadow's wildcard rules

Shadow's bus held 30 rules that match a key by EventBridge's `wildcard`, beside 31 rules that match the end of a key by `suffix`, after [PR #361](https://github.com/l3a0/ithildin-runtime/pull/361) moved every route to matching by ending. Each event a wildcard rule hears also reaches the same reader's queue through its twin, the suffix rule with the ending after the pattern's last `*`. So the 30 wildcard rules carry no event their twins miss, and each such event reaches its reader twice. The apply never deletes a rule, so deleting them is the owner's step, once, as [#362](https://github.com/l3a0/ithildin-runtime/issues/362) says. The pull request that drops them from `infra/shadow/routes.json` merges after this step.

1. **Pick a time between sessions.** Each twin carries its wildcard rule's events, so a session would lose none. Running between sessions keeps every event of one session reaching its reader the same number of times. Shadow runs no session until the pull request under [#323](https://github.com/l3a0/ithildin-runtime/issues/323) that adds shadow's VM group merges.
2. **Reach the shadow account**, as [Reach the shadow account](#reach-the-shadow-account) says, with the role's short-lived keys exported and the account checked.
3. **Check that shadow is as `main` says.** In a checkout of `main`, run `tofu -chdir=infra/shadow init -backend-config=$HOME/.config/ithildin-runtime/shadow.tfbackend`, as step 9 of shadow's [Set it up, before the merge that adds it](#set-it-up-before-the-merge-that-adds-it-1) does, then `tofu -chdir=infra/shadow plan`, and expect "No changes". That shows every rule, its target and each queue's policy as `main` writes them, and `main`'s policy for each queue admits both a wildcard rule and its twin. The script reads no queue policy, so this plan is what shows each twin's events reach its queue. A plan that shows any change stops the step: re-run the apply of `main` with `gh workflow run infra.yml --repo l3a0/ithildin-runtime --ref main`, and plan again.
4. **Read the pairs.** From a checkout of the pull request's branch, run `uv run python scripts/delete_shadow_wildcard_rules.py`. Expect 30 lines, each a wildcard rule beside its twin, then "30 wildcard rules, each with a twin" and "nothing deleted". The script reads every rule of the `ithildin-shadow-` prefix and pairs each wildcard rule with its twin: an enabled rule whose pattern is the wildcard rule's with the key matched by its ending, and whose target is the same queue in the same form. It also checks that the bus holds every rule the branch's routes file lists, enabled, as the file writes it. Where either check fails, it prints "refused, nothing deleted" and the reason, and the step stops there.
5. **Delete them.** Run the same command with `--delete`. It removes each wildcard rule's target, then deletes the rule, one rule at a time, then reads the bus again. Expect "deleted 30 rules" and "check passed". It can end two other ways.
   - **"stopped", or a traceback.** AWS refused a call, could not be reached or found no keys, and the line names the call or the error, or the run was interrupted. Check the keys and the account as step 2 says, then run it again. It deletes the rules left, and a run that finds none prints "no wildcard rule is left on shadow's bus" once the bus holds every rule the routes file lists.
   - **"check failed" or "refused".** A rule the line names is gone, disabled or changed. Run it no further, and read the rule with `aws events describe-rule --name <rule>` and `aws events list-targets-by-rule --rule <rule>`. Then set it back as `main` writes it, and start again at step 3.
     - A disabled rule: run `aws events enable-rule --name <rule>`. The apply leaves a rule's state as it finds it, and its guard stops while any rule is disabled.
     - A target the routes file does not name: run `aws events remove-targets --rule <rule> --ids <its id>`. OpenTofu does not manage a target it did not make.
     - A rule that is gone, or whose pattern or queue changed: re-run the apply of `main` with the `gh workflow run` command in step 3, which also puts back any wildcard rule already deleted.
6. **Check the pull request's plan.** On the branch, after the same `init`, run `tofu -chdir=infra/shadow plan -out=shadow.tfplan` and `tofu -chdir=infra/shadow show -json shadow.tfplan | python3 infra/ci/refuse_route_deletes.py --environment shadow`, then delete `shadow.tfplan`, which holds the account's ARNs and which git ignores. Expect "the plan deletes, replaces and disables no queue, rule, target or queue policy". OpenTofu finds the deleted rules gone and drops them from its state, so the plan only narrows each queue's policy to the rules left.
7. **Merge the pull request**, and check that its `Infra` run's `tofu apply (shadow)` job passed.

No session-start check of a release's rules is built yet, so a pin rolled back to a release from before [PR #361](https://github.com/l3a0/ithildin-runtime/pull/361) starts, though `ithildin pin set` refuses it, and its readers hear their events through the suffix rules. When that check is built, it compares the key endings a release hears rather than rule names, as item 11 of [#347](https://github.com/l3a0/ithildin-runtime/issues/347) says.

Two orders go wrong, and neither deletes a rule without its twin.

- **The pull request merged before step 5.** Its plan deletes the 30 rules, so the guard stops its apply. Run steps 2 to 5, with step 3's plan expecting only that deletion and each queue's policy narrowed to the rules left, then re-run the apply with `gh workflow run infra.yml --repo l3a0/ithildin-runtime --ref main`. In this order the apply of `main` stops at the guard while any wildcard rule is left, so where step 5 says to re-run it, revert this pull request instead, and its merge's apply puts the rules back.
- **Any apply of `main` ran between steps 5 and 7**, from a merge that changes `infra/`, `host/` or `.ubuntu-version`, or a re-run of the `Infra` workflow. It creates the 30 wildcard rules again, because `main`'s routes file still holds them, and each event a wildcard rule hears again reaches its reader twice. Run steps 3 to 6 again before merging.

To put the 30 rules back before the pull request merges, re-run the apply of `main` with the same `gh workflow run` command. After it merges, a revert of it does the same.

### Set up the paper environment

Paper is the stage after shadow, and its account must hold its roles, its bucket and its routes before anything paper runs can start. [#396](https://github.com/l3a0/ithildin-runtime/issues/396) built the roles and the bucket, and [#425](https://github.com/l3a0/ithildin-runtime/issues/425) the routes and these steps. Paper's VM group starts with no VM, and its one VM starts only once the first promotion has written paper's release pin, as [Start paper's VM after the first promotion](#start-papers-vm-after-the-first-promotion) says. Until then nothing runs on paper, and paper's session-ready check pages at each weekday's due time, because no VM is ready. The dead-man check stays paused until a VM first pings it. The configuration sits under `infra/paper/`, in four parts.

1. `infra/paper/bootstrap/` holds the state bucket, GitHub's OIDC provider, every role paper runs, the VM change role, the image build's role, Auto Scaling's and EC2 Image Builder's service-linked roles where the account lacks them, the two permissions boundaries, and a budget alarm at 75 US dollars a month with the account's alarm topic. It calls `infra/modules/bootstrap`, as shadow's does. The owner applies it.
2. `infra/paper/bucket/` holds paper's bucket, from `infra/modules/bucket`. The owner applies it, and no workflow does.
3. `infra/paper/` holds the queues and rules `infra/paper/routes.json` lists, and paper's session-ready check, in `session_ready.tf`. `.github/workflows/infra.yml`'s `tofu apply (paper)` job applies it after each merge that changes `infra/`, `host/`, `.ubuntu-version` or the workflow, and on a manual dispatch from `main`. The owner applies it once by hand, before the merge that adds the job.
4. `infra/paper/vm/` holds paper's VM group, its launch template, its network and its image's build, from `infra/modules/vm`, under the state key `paper-vm/terraform.tfstate`. `.github/workflows/infra.yml`'s `tofu apply (paper VM)` job applies it with the VM change role, only for a push that changes a file paper's VM reads or a dispatch from `main`, in the `paper-vm` environment, which names no reviewer. [Set paper's VM up, before the merge that adds its job](#set-papers-vm-up-before-the-merge-that-adds-its-job) gives the steps.

Paper's roles differ from shadow's only where the module's inputs say. Paper has no deploy role. Its apply role passes no VM role and refuses every VM change, as every role paper's bootstrap writes a policy for does apart from two: the VM change role, and the promotion check's route role, which may only send the check's page. The VM change role, `ithildin-paper-vm-change`, holds the VM's grants instead, assumed only by paper's VM job on `main` in the `paper-vm` GitHub environment. Paper alone has the promotion role and the promotion check's route role, as [Turn paper's promotion job on](#turn-papers-promotion-job-on) says. Its execution role keeps no simulated broker's log, and its monitoring role replays nothing. Paper's account bakes its own VM image, as [Where the VM's image comes from](architecture/07-deployment.md#where-the-vms-image-comes-from) says.

#### Reach the paper account

Every command below runs as the paper account's `OrganizationAccountAccessRole`, which paper's bucket policy admits as the owner's role. It is reached the way [Reach the shadow account](#reach-the-shadow-account) reaches shadow's.

1. The `ithildin-owner` user holds `assume-paper-admin`, which allows `sts:AssumeRole` on the paper account's `OrganizationAccountAccessRole` alone, beside its `assume-test-admin` and `assume-shadow-admin`.
2. An AWS CLI profile in `~/.aws/config`, named `ithildin-paper`, assumes the role from it, in the same form as shadow's profile with the paper account's id. Sign in with `aws login --profile ithildin-owner` before using it. The `ithildin` tool reaches `paper1` through this profile, as [How to run the tool](#how-to-run-the-tool) says.
3. Before each step below, check that `aws sts get-caller-identity --query Account --output text` prints the paper account, so nothing lands in shadow's.

Run OpenTofu with the role's short-lived keys in the shell's environment, in a terminal tab of its own. Run `eval "$(aws configure export-credentials --profile ithildin-paper --format env)"`, then `unset AWS_PROFILE` and `export AWS_REGION=us-east-1`. End shadow's keys first, by the last step of [Reach the test account](#reach-the-test-account), in every tab that exported them, and end paper's the same way when done.

#### Set paper up, before the merge that adds its apply job

The order matters, and each step needs the one before it. The merge that adds `tofu apply (paper)` runs it at once, and the job refuses an empty secret, so every step below runs before that merge. Steps 1 to 3 repeat the first steps [PR #426](https://github.com/l3a0/ithildin-runtime/pull/426) listed. Where those already ran, check each one's result rather than run it again.

1. **Create the account.** Create the `ithildin-paper` account in the organization from the management account, signed in as [Where these steps run](#where-these-steps-run) says, as shadow's was, then grant `ithildin-owner` `assume-paper-admin` and add the `ithildin-paper` profile, as [Reach the paper account](#reach-the-paper-account) says.
2. **Create the state bucket and apply the bootstrap and the bucket**, in the tab holding paper's keys.
   1. Run `aws iam get-role --role-name AWSServiceRoleForAutoScaling --query Role.Arn --output text`. A new account answers with an error naming `NoSuchEntity`, and the bootstrap then creates the role. Where it prints an ARN, add `-var adopt_autoscaling_role=true` to every `apply` and `plan` of the bootstrap below. Then run `aws iam get-role --role-name AWSServiceRoleForImageBuilder --query Role.Arn --output text` the same way, and where it prints an ARN, add `-var adopt_imagebuilder_role=true`. Any other error means stop.
   2. Run `aws s3api create-bucket --bucket <paper's state bucket>` under a name of the owner's choosing, then `printf 'bucket = "%s"\n' <paper's state bucket> > ~/.config/ithildin-runtime/paper.tfbackend`.
   3. Run `tofu -chdir=infra/paper/bootstrap init -backend-config=$HOME/.config/ithildin-runtime/paper.tfbackend`, then `tofu -chdir=infra/paper/bootstrap apply -var state_bucket=<paper's state bucket> -var lake_bucket=<marketlake's bucket>`. From the merge that adds the promotion job, every apply and plan of paper's bootstrap also takes `-var push_destination_arn=<the destination's ARN>`, which step 5 creates, as [Turn paper's promotion job on](#turn-papers-promotion-job-on) says. A first apply plans, besides the promotion job's resources that step 1 of [Turn paper's promotion job on](#turn-papers-promotion-job-on) lists, `1 to import, 60 to add`, with one more import and one fewer add for each variable sub-step 1 added, so `2 to import, 59 to add` with one and `3 to import, 58 to add` with both, with no role named `ithildin-paper-deploy` and no policy named `ithildin-paper-apply-vm`. Answer no to anything else.
   4. Run `tofu -chdir=infra/paper/bucket init -backend-config=$HOME/.config/ithildin-runtime/paper.tfbackend`, then `tofu -chdir=infra/paper/bucket apply`. A first apply plans `9 to add`.
   5. Read paper's bucket policy back, and expect `2`, one for each refusal that names `drills/`, which [Drill shadow before paper's gate](#drill-shadow-before-papers-gate) asks for before paper's first drill record:

      ```bash
      aws s3api get-bucket-policy --profile ithildin-paper --region us-east-1 --bucket ithildin-runtime-paper --query Policy --output text | grep -o 'drills/\*' | wc -l
      ```

3. **Subscribe an address to `ithildin-paper-alarms`** and confirm it, by the steps in [Confirm an alarm email subscription](#confirm-an-alarm-email-subscription), with `<region>` `us-east-1`.
4. **Write the ping and push addresses**, as step 5 of shadow's [Set it up, before the merge that adds it](#set-it-up-before-the-merge-that-adds-it-1) does, with paper's names. Create paper's ntfy topic under a name nobody can guess, then paper's dead-man check in marketlake's healthchecks.io project.
   1. Name the check `ithildin-paper-paper`, give it the schedule and the grace [Set the dead-man check's schedule](#set-the-dead-man-checks-schedule) gives, `0,20,40 10,11,12,13,14,15 * * 1-5` as shadow's, and write its description as shadow's sub-step 2 does.
   2. Before adding paper's integration, note on the project's Integrations page which checks each integration reaches. Add an ntfy integration that posts to paper's topic, give it to `ithildin-paper-paper` alone, and turn every integration but email and paper's ntfy off on paper's check. Read the result back: paper's ntfy integration reaches paper's check alone, and every other integration reaches the checks the note lists.
   3. Write the topic's address with `read -rs address`, then `aws ssm put-parameter --name /ithildin/paper/heartbeat/push_topic --type SecureString --value "$address"`, then `unset address`. Write the check's own ping address, `https://hc-ping.com/<uuid>`, the same way under `/ithildin/paper/heartbeat/dead_man`.
   4. Send the check a failure through the address the VM will read, with `address="$(aws ssm get-parameter --name /ithildin/paper/heartbeat/dead_man --with-decryption --query Parameter.Value --output text)" && curl -sS -w ' HTTP %{http_code}\n' "$address/fail"; unset address`. Expect `OK HTTP 200`, the check to read down, and the page on paper's topic and in the inbox, and on no other topic, shadow's included. Any other answer means the parameter is wrong, so write it again with `--overwrite` and send the failure again.
   5. Pause the check in the web UI, and leave its manual resume option off, so paper's VM's first ping resumes it. A paused check pages nothing until that ping.
5. **Create the push route's connection and destination**, by the steps in [Write the session-ready route's address](#write-the-session-ready-routes-address), with `<e>` `paper`, so both are named `ithildin-paper-push`. Keep the destination's ARN. It becomes the `paper` environment's `PAPER_PUSH_DESTINATION_ARN` secret before the merge that starts paper's VM, whose session-ready check reads it, as [Start paper's VM after the first promotion](#start-papers-vm-after-the-first-promotion) says.
6. **Write paper's hard caps blob**, `accounts/paper1/caps.json` in `ithildin-runtime-paper`, as step 7 of shadow's [Set it up, before the merge that adds it](#set-it-up-before-the-merge-that-adds-it-1) writes shadow's, with `paper1` for `shadow1` in the blob, the check and both commands. The owner sets each value, because a cap is a capital limit. Write `"release_needs_blob": false` and the six holding causes, as [Say who may clear a halt on the account](#say-who-may-clear-a-halt-on-the-account) and [Say which faults hold the account](#say-which-faults-hold-the-account) say for paper, and expect the check to print `False True` on the copy read back. Once [Pin the broker account's settings](#pin-the-broker-accounts-settings) adds `account_settings`, that check prints `False False`, and the check in its step 4 is the one to run.
7. **Set up the `paper` GitHub environment.** Run `scripts/setup-repo.sh l3a0/ithildin-runtime`, which creates it, limited to `main` with no reviewer, as `shadow` is. The script also makes paper's `paper-vm` environment, limited to `main` with no reviewer. Step 5 of [Add paper's VM change role and the paper-vm environment](#add-papers-vm-change-role-and-the-paper-vm-environment) has a table of what any stop means. It comes after the `paper` environment exists, so set its secrets either way. Then set its first two secrets, each with `gh secret set <name> --env paper --repo l3a0/ithildin-runtime`, which asks for its value, so none enters the shell's history. The third waits for [Start paper's VM after the first promotion](#start-papers-vm-after-the-first-promotion). No tracked file names the paper account.

   **Table:** The `paper` environment's secrets, and where each value comes from

   | Secret | Value | Read by |
   | --- | --- | --- |
   | `AWS_PAPER_APPLY_ROLE_ARN` | `tofu -chdir=infra/paper/bootstrap output -raw apply_role_arn` | `infra.yml`'s `tofu apply (paper)` job |
   | `TF_STATE_BUCKET_PAPER` | The state bucket's name from step 2 | the same job |
   | `PAPER_PUSH_DESTINATION_ARN` | The destination's ARN from step 5, set as [Start paper's VM after the first promotion](#start-papers-vm-after-the-first-promotion) says | the same job, for the session-ready check in `infra/paper` |

8. **Apply the routes**, from the build's branch, with `tofu -chdir=infra/paper init -backend-config=$HOME/.config/ithildin-runtime/paper.tfbackend` and then `tofu -chdir=infra/paper apply`. A first apply plans `92 to add`: a queue, a dead-letter queue, a queue policy and a redrive policy for each of the 7 workers, and a rule and a target for each of the 32 routes. Every name starts `ithildin-paper-`. Once `infra/paper` holds the session-ready check, every `plan` or `apply` of it from the laptop also takes `-var push_destination_arn=<the destination's ARN>`, as the paper apply job passes it, read as step 2 of [Start paper's VM after the first promotion](#start-papers-vm-after-the-first-promotion) reads it.
9. **Grant paper's data worker the lake.** Put the data role's ARN, from `tofu -chdir=infra/paper/bootstrap output -raw data_role_arn`, under `paper` in marketlake's `RUNTIME_READERS` secret and in its `live.tfvars`, as step 4 of [l3a0/marketlake#1051](https://github.com/l3a0/marketlake/issues/1051) says and shadow's step 10 does, and apply marketlake's `infra/live/` from the laptop. A `live.tfvars` without paper's line drops paper's grant at the owner's next laptop apply of marketlake. Until then every download paper's data worker makes is refused.

Then end paper's keys, as [Reach the paper account](#reach-the-paper-account) says. Putting paper's broker key in Parameter Store is the owner's step too, as [Give paper its broker key and open its account](#give-paper-its-broker-key-and-open-its-account) says. It waits for a run of paper's three drill commands, made just before the write, that meets all three conditions of [What the drill after an attach shows](#what-the-drill-after-an-attach-shows), and no key is written while a change's or a detach's hold stands.

Two checks follow the merge.

1. The merge's own `Infra` run is the apply role's first plan of paper, because step 8 ran as the owner's role. Check that its `tofu apply (paper)` job ends with no changes to apply. A grant the apply role lacks fails that run with AWS's "access denied" naming the action, which is fixed as shadow's first check says, with paper's bootstrap.
2. In a checkout of `main`, run step 2's `init` and `plan` for each of `infra/paper/bootstrap` and `infra/paper/bucket` with the same variables, and expect no changes, because both were applied from a branch.

After every apply of paper's bootstrap, check that `ithildin-paper-alarms` still has its confirmed subscription, as test's section says, and subscribe again by step 3 where none is left.

#### Change a role's grant or the bucket's settings on paper

Paper's and shadow's bootstraps both call `infra/modules/bootstrap`, and their buckets both call `infra/modules/bucket`, so a change merged there reaches paper only when the owner applies paper's configuration again from `main`. Apply shadow's as [Change a role's grant or the bucket's settings](#change-a-roles-grant-or-the-buckets-settings) says, then paper's.

1. In a checkout of `main`, in a tab holding paper's keys, run step 2's `init` and `apply` of [Set paper up, before the merge that adds its apply job](#set-paper-up-before-the-merge-that-adds-its-apply-job) for the bootstrap, the bucket, or both, saving and checking the plan before each apply, as [Check a plan before an apply](#check-a-plan-before-an-apply) says.
2. The plan shows what `main` changed since paper's last apply of that configuration. Stop at step 2 of [Check a plan before an apply](#check-a-plan-before-an-apply) on anything added or destroyed that those changes do not mean.
3. After an apply of the bootstrap, check the alarm topic's subscription, as the section above says.
4. End paper's keys.

A component that starts a read or a write no grant allows halts on paper until paper's apply.

##### Add paper's VM change role and the `paper-vm` environment

These steps apply the merge that adds paper's VM change role, its image build's role and Image Builder's service-linked role, first to shadow's account and then to paper's. Run them before the merge that adds paper's VM job, `tofu apply (paper VM)`. That job assumes the role and waits in `paper-vm`, so both must exist before it merges.

Where an `aws` or `tofu` command below fails with an error naming credentials, a token, `ExpiredToken` or `AccessDenied`, the tab most likely lacks that account's live keys. Get them again, as [Reach the shadow account](#reach-the-shadow-account) or [Reach the paper account](#reach-the-paper-account) says, check that `aws sts get-caller-identity --query Account --output text` prints that account, and run the command again once, unless it is an `apply` whose error holds a line the next paragraph lists. Where the same error comes back, stop and read it, because a policy refused the request.

An `apply` that stops part of the way, for that reason or any other, usually saves what it made to the state and releases its lock. Where its error holds one of these three lines, run nothing more against that configuration and stop this section with its error.

1. `Error acquiring the state lock`: this apply could not take the lock, most often because another run holds it or an earlier run left it, and it made nothing.
2. `Error releasing the state lock`: the apply may have left its lock behind.
3. `Failed to save state`: the state may not hold what the apply made.

After `Failed to save state`, keep what the apply made, because nothing else records it. `-chdir` writes it to `errored.tfstate` in the configuration's folder, `infra/shadow/bootstrap/` or `infra/paper/bootstrap/`. Where the error also says `Failed to create local state file`, it printed the state in the terminal instead, so copy that at once into a file outside the checkout, under `~/.config/ithildin-runtime/`, before closing the tab. Git ignores `errored.tfstate`, so it cannot be staged by mistake.

After any of the three lines, file an issue in the slice's milestone, with a kind label and `band:1`, and mark [#513](https://github.com/l3a0/ithildin-runtime/issues/513) as blocked by it, because every later apply of that bootstrap waits on it, its rollback included, and so does that job. The issue is public, so it names only which of the three lines the error held, which configuration ran and, after `Failed to save state`, the name of the file that holds the state, and never pastes the error, which can name the state bucket, the account or the laptop's user. Keep the error's full text in a file under `~/.config/ithildin-runtime/`, outside the checkout. Clearing the lock or pushing the state and then applying can drop from the state what an apply made, so that waits for steps written on that issue.

1. **Apply shadow's bootstrap first.**
   1. Open a tab holding shadow's keys, as [Reach the shadow account](#reach-the-shadow-account) says.
   2. From the root of a checkout of `main` that holds this merge, so run `git pull` first, run `tofu -chdir=infra/shadow/bootstrap init -backend-config=$HOME/.config/ithildin-runtime/shadow.tfbackend`.
   3. Run `ls infra/shadow/bootstrap/moved.tf && tofu -chdir=infra/shadow/bootstrap apply -var state_bucket=<shadow's state bucket> -var lake_bucket=<marketlake's bucket> -var push_destination_arn=<the destination's ARN>`, the last once the drift check has merged. The `ls` in front stops an apply from a checkout that predates `infra/modules/bootstrap`, which would plan destroying every role. Shadow's [Set it up, before the merge that adds it](#set-it-up-before-the-merge-that-adds-it-1) gives the reason in full. Where it prints `No such file or directory`, run the commands again from the root of an up-to-date checkout of `main`, and stop if `main` lacks the file.
   4. Expect `Plan: 0 to add, 0 to change, 0 to destroy.` and four lines that say a resource `has moved` from an address ending in `[0]`:
      1. The image build's role.
      2. Its instance profile.
      3. Its policy.
      4. Image Builder's service-linked role.

      Where it prints `No changes.` and no `has moved` line, run `tofu -chdir=infra/shadow/bootstrap state list | grep -x module.bootstrap.aws_iam_role.image`. Where that prints the address, an earlier apply made the moves, so end shadow's keys and go on to step 2. Where it prints nothing, the checkout predates the merge, so run `git pull` and sub-steps 2 and 3 again. Answer no to any other plan, and stop with nothing applied.
   5. After the apply, check that `ithildin-shadow-alarms` still has its confirmed subscription, as shadow's section says after every apply of its bootstrap. Then end shadow's keys.
2. **Check paper's account for Image Builder's role**, in a tab holding paper's keys: run `aws iam get-role --role-name AWSServiceRoleForImageBuilder --query Role.Arn --output text`. An error naming `NoSuchEntity` means the bootstrap creates the role. Where it prints an ARN, add `-var adopt_imagebuilder_role=true` to the `apply` below. Any other error, apart from those the lead-in names, means stop.
3. **Apply paper's bootstrap** from the same checkout as step 1.
   1. Read the push destination's ARN with `aws events describe-api-destination --name ithildin-paper-push --query ApiDestinationArn --output text`. An error naming `ResourceNotFoundException` means paper's push destination is gone, so the promotion check's pushes reach nobody, while its emails still arrive. Stop with nothing applied. A restored destination has a new ARN, which moves the promotion check's route, and [#504](https://github.com/l3a0/ithildin-runtime/issues/504) owns restoring it and drilling the route after. Record on [#504](https://github.com/l3a0/ithildin-runtime/issues/504) that the destination is gone, and that the restore's apply of paper's bootstrap also makes the 11 listed below. Take its `deferred` label off, give it `band:1`, and mark [#513](https://github.com/l3a0/ithildin-runtime/issues/513) as blocked by it, because this stop blocks that job. Steps 4 and 5 may still run, while step 6 waits with this step, so end paper's keys after step 5. This section resumes at step 3 once the destination is restored. Any other error, apart from those the lead-in names, means stop.
   2. Run `tofu -chdir=infra/paper/bootstrap init -backend-config=$HOME/.config/ithildin-runtime/paper.tfbackend`, then `tofu -chdir=infra/paper/bootstrap apply -var state_bucket=<paper's state bucket> -var lake_bucket=<marketlake's bucket> -var push_destination_arn=<the ARN>`. Every apply of paper's bootstrap takes that variable, as [Turn paper's promotion job on](#turn-papers-promotion-job-on) says.
   3. Read the plan.
      - `Plan: 11 to add, 0 to change, 0 to destroy.`, or `1 to import, 10 to add` where the apply carries `-var adopt_imagebuilder_role=true`: answer yes. The 11 are listed below.
      - `Plan: N to add, 0 to change, 0 to destroy.` with N under 11, or `1 to import` beside them, each one of the 11 by name, after an apply that stopped part of the way: answer yes, as the paragraph below the 11 says. A plan that replaces one of the 11 is any other plan.
      - `No changes.`: run step 6's `output` command. An ARN that ends in `:role/ithildin-paper-vm-change` means an earlier apply made the 11, so go on to step 4. Otherwise the checkout predates the merge, so run `git pull` and this step again.
      - Any other plan: answer no, and stop with nothing applied.
   4. After the apply, check the alarm topic's subscription, as [Set paper up, before the merge that adds its apply job](#set-paper-up-before-the-merge-that-adds-its-apply-job) says after every apply of paper's bootstrap.

   The 11 are these.

   1. The VM change role `ithildin-paper-vm-change`, its inline policy `change-papers-vm`, and its managed policy `ithildin-paper-vm-change-vm`.
   2. The image build's role `ithildin-paper-image`, its instance profile and its inline policy `build-papers-image`.
   3. Image Builder's service-linked role.
   4. Four entries in the two exclusive lists, which hold each role to its one inline policy and its attached ones: one for `image` and one for `vm-change` in each list.

   An apply that fails part of the way leaves some of the 11 made. Where its error holds none of the three lines the section's lead-in lists, the state holds them, so run the same `apply` again, and expect it to plan only those of the 11 still missing, by name. Where it failed because Image Builder's role already exists, run it again with `-var adopt_imagebuilder_role=true`, and expect `1 to import` beside the rest. Check the alarm topic's subscription after that apply too.
4. **Check paper's block on public sharing of machine images**, with paper's keys: run `aws ec2 get-image-block-public-access-state --query ImageBlockPublicAccessState --output text` and expect `block-new-sharing`. Where it prints `unblocked`, run `aws ec2 enable-image-block-public-access --image-block-public-access-state block-new-sharing`, and check again after ten minutes, because AWS takes up to that long and reads `unblocked` meanwhile. Where it still reads `unblocked` after that, run the `enable` command again later. Steps 5 and 6 do not wait on it, but paper's first bake, in the run of the merge that adds paper's VM job, does, as [Where the VM's image comes from](architecture/07-deployment.md#where-the-vms-image-comes-from) says.
5. **Create the `paper-vm` GitHub environment**, from the root of the same checkout as step 3. The script creates it limited to `main`, with no required reviewer, as `paper-promotion` is, so the owner's merge is the only step before paper's VM job runs ([What guards the key inside each environment's account](architecture/07-deployment.md#what-guards-the-key-inside-each-environments-account)). On an existing `paper-vm` that still names a reviewer, the script removes it and keeps its wait timer and branch rule.
   1. Run `DRY_RUN=1 scripts/setup-repo.sh l3a0/ithildin-runtime` and read what it would send. A dry run writes nothing but makes the reads that come before each write, so a failed read stops it with the line a real run prints. On `paper-vm` it lists the write that limits it to `main` until a real run has made it, and, where it still names a reviewer, the write that removes the reviewer, with its body. Where it prints no `paper-vm` line at all and its output closes with the paragraph that starts `Done with the GitHub side.`, the checkout predates the merge, so run `git pull` and the dry run again.
   2. Run `scripts/setup-repo.sh l3a0/ithildin-runtime`. It exits 0, and its last `paper-vm` line is `environment: paper-vm has no required reviewer`, or `environment: paper-vm reads back with no required reviewer` where it removed one. Check on `paper-vm`'s page under the repository's Settings, Environments, that its deployment branches and tags list `main` alone, and remove any other rule there, because the script leaves it.
   3. If a run stops, find its line in the table below, do what the row says, and run the script again. Where the same stop comes back twice, stop re-running and read what `gh` answered. Where it answered `nothing`, or the line shows no answer, run the same read by hand, such as `gh api repos/l3a0/ithildin-runtime/environments/paper-vm`, and read the error `gh` prints.

      **Table:** The stops of `scripts/setup-repo.sh`, what each means and what to do

      | The script prints | What it means | What to do |
      | --- | --- | --- |
      | `missing <file>`, `no labels were applied`, or a Python traceback before the first `label:` line. A ruleset file that does not parse goes on to print `creating ruleset ''`, with empty quotes, and then `gh`'s error | The checkout lacks a file the script reads, or a file it reads does not parse or holds no label | Run the script from an up-to-date checkout of `main` |
      | `cannot read rulesets for l3a0/ithildin-runtime.` | `gh` is not logged in, cannot reach GitHub, or GitHub refused the read | Run `gh auth status` and log in. Where it is logged in, run `gh api repos/l3a0/ithildin-runtime/rulesets` and read its error |
      | `gh`'s own error, such as `(HTTP 403)` or `(HTTP 404)`, right after `creating ruleset` with a name in its quotes, or `updating ruleset` | The login can read the repository but most likely lacks admin on it. A 422 means GitHub rejected the ruleset itself | Log in as the owner, who holds admin, or wait a few minutes where the error names a rate limit. Read the message on a 422 |
      | `... cannot be read, so the script stops here (gh answered: nothing)`, or the same from `cannot be read back` or `its branch policies cannot be read` | `gh` printed no answer, which usually means the connection dropped | Wait a few minutes |
      | The same line with `"status":"403"` or another status in what `gh` answered | GitHub refused or failed the read. A 403 or 429 usually means a rate limit, and a 5xx a fault on GitHub's side | Wait a few minutes |
      | `the write that removes its reviewer failed`, `the write that limits it to custom branch policies failed` or `the write that allows main failed` | GitHub refused a write, and `gh`'s error just above says why | Fix what `gh`'s error names |
      | `still reads back the reviewer '...'` | GitHub took the write but still names a reviewer | Remove the reviewer on `paper-vm`'s page under the repository's Settings, Environments, and save |
      | Only `gh`'s own error, right after `label: <name>` or `pages: enabling, source GitHub Actions` | GitHub refused a write the script makes before any environment | Fix what `gh`'s error names, or wait a few minutes where it names a rate limit. Stop if it comes back |

      Merge no job that uses `paper-vm` until a real run, not a dry run, exits 0 with a line sub-step 2 names, and its page lists `main` alone.

   [Set paper's VM up, before the merge that adds its job](#set-papers-vm-up-before-the-merge-that-adds-its-job) sets the environment's secrets.
6. **Check the role's ARN** with `tofu -chdir=infra/paper/bootstrap output -raw vm_change_role_arn`, and expect an ARN that ends in `:role/ithildin-paper-vm-change`. Where it prints anything else, and the error is none of those the section's lead-in names, step 3's apply did not finish, so run it again as step 3's paragraph on a failed apply says. Step 2 of [Set paper's VM up, before the merge that adds its job](#set-papers-vm-up-before-the-merge-that-adds-its-job) sets it as a secret of `paper-vm`. Then end paper's keys.

#### Remove the reviewer from `paper-vm`

Run this once, after the owner merges [PR #694](https://github.com/l3a0/ithildin-runtime/pull/694), part of [#687](https://github.com/l3a0/ithildin-runtime/issues/687). Until it runs, the live `paper-vm` environment still names the owner as its reviewer, so each run of paper's VM job still waits for an approval.

1. From the root of an up-to-date checkout of `main`, run `DRY_RUN=1 scripts/setup-repo.sh l3a0/ithildin-runtime`. Expect `environment: paper-vm, removing its required reviewer (was: ...)`, then a `[dry-run]` line with the body it would send, which holds `"reviewers": []` and keeps the environment's wait timer and branch rule.
2. Run `scripts/setup-repo.sh l3a0/ithildin-runtime`. Expect it to exit 0, with `environment: paper-vm reads back with no required reviewer` as its last `paper-vm` line.
3. Where a run of paper's VM job is waiting for review when the script runs, it still waits, because GitHub fixes a run's rules when the job queues. Approve or reject that one run on its page, or let it time out after 30 days.
4. Where the run stops, find its line in the table in step 5 of [Add paper's VM change role and the `paper-vm` environment](#add-papers-vm-change-role-and-the-paper-vm-environment), and do what the row says.

#### Set paper's VM up, before the merge that adds its job

Paper's VM job, `tofu apply (paper VM)` in `.github/workflows/infra.yml`, plans and applies `infra/paper/vm` under paper's VM change role, in the `paper-vm` GitHub environment. It runs only for a push that changes a file paper's VM reads, or for a dispatch from `main`, with no approval, because `paper-vm` names no reviewer. The merge that adds it changes such files, so it runs at once, and it refuses an empty secret. So these steps run before that merge.

1. **Check that the VM change role and `paper-vm` exist.** [Add paper's VM change role and the `paper-vm` environment](#add-papers-vm-change-role-and-the-paper-vm-environment) makes both. Where it ran, check its result rather than run it again: its step 6 prints the role's ARN, and a real run of `scripts/setup-repo.sh l3a0/ithildin-runtime` exits 0 with a line its sub-step 2 of step 5 names. Where it did not run, run it first.
2. **Set `paper-vm`'s three secrets**, in a tab holding paper's keys, from the root of the checkout of `main` that step 1's section used, after its `init` of `infra/paper/bootstrap`.

   **Table:** The `paper-vm` environment's secrets, and where each value comes from

   | Secret | Value | Read by |
   | --- | --- | --- |
   | `AWS_PAPER_VM_CHANGE_ROLE_ARN` | `tofu -chdir=infra/paper/bootstrap output -raw vm_change_role_arn` | `infra.yml`'s `tofu apply (paper VM)` job |
   | `TF_STATE_BUCKET_PAPER` | Paper's state bucket, the name `~/.config/ithildin-runtime/paper.tfbackend` holds | the same job, whose state key is `paper-vm/terraform.tfstate` |
   | `PAPER_LAKE_BUCKET` | marketlake's bucket, the value paper's bootstrap takes as `lake_bucket` | the same job, which passes it to the VM's start-up data |

   Run `tofu -chdir=infra/paper/bootstrap output -raw vm_change_role_arn | gh secret set AWS_PAPER_VM_CHANGE_ROLE_ARN --env paper-vm --repo l3a0/ithildin-runtime`. Then run `gh secret set TF_STATE_BUCKET_PAPER --env paper-vm --repo l3a0/ithildin-runtime` and `gh secret set PAPER_LAKE_BUCKET --env paper-vm --repo l3a0/ithildin-runtime`, each of which prompts for its value, so no value enters the shell's history.
3. **Check the secrets** with `gh secret list --env paper-vm --repo l3a0/ithildin-runtime`, and expect the three names. It prints names and dates, never a value. Then end paper's keys.
4. **Merge at any time.** The image's key names no environment from this merge on, so shadow's key changes too. Shadow's `tofu apply (shadow)` job of the same merge builds a new image, which takes 20 to 40 minutes, and refreshes shadow's VM onto it. Its rollout is shadow's usual one, and a failure is cleared as [Clear a failed VM rollout](#clear-a-failed-vm-rollout) and [Clear a failed build of the VM's image](#clear-a-failed-build-of-the-vms-image) say.

#### Check paper's VM after the merge that adds its job

Run this once, as the first step after the merge that adds `tofu apply (paper VM)`, and record the result on [#397](https://github.com/l3a0/ithildin-runtime/issues/397). It measures paper's first bake, as [Drill shadow's first baked image](#drill-shadows-first-baked-image) did shadow's, and is the first half of paper's VM group rollback drill: the group the merge makes holds no VM. The second half is the raise to a capacity of 1, whose rollout waits for a VM in service, as [Start paper's VM after the first promotion](#start-papers-vm-after-the-first-promotion) says.

1. **Find the run.** The merge's `Infra` run holds `tofu apply (paper VM)`, which runs with no approval.
2. **Read the job.** Expect it to pass, and its summary to list a `create` of `module.vm.aws_autoscaling_group.vm`, of `module.vm.aws_launch_template.vm`, of the VM's network and of the image's five build records, `module.vm.aws_imagebuilder_image.vm[…]` among them, and no `update`, `replace` or `delete`. Its `Apply` step builds the image, and its `Roll the VM out` step checks a group with no VM. Where it fails, [Clear a failed build of the VM's image on paper](#clear-a-failed-build-of-the-vms-image-on-paper) and [Clear a failed VM rollout on paper](#clear-a-failed-vm-rollout-on-paper) say what to do.
3. **Read the group**, in a tab holding paper's keys, as [Reach the paper account](#reach-the-paper-account) says, with `aws autoscaling describe-auto-scaling-groups --auto-scaling-group-names ithildin-paper-vm --query 'AutoScalingGroups[0].[DesiredCapacity,length(Instances)]' --output text`, and expect `0` and `0`.
4. **Time the build**, in the tab step 3 used, holding paper's keys, with the three commands of step 2 of [Drill shadow's first baked image](#drill-shadows-first-baked-image) and `Values=paper` in the third. Skip that step's opening instruction to reach shadow's account, and run all three commands. Where it is past 40 minutes, the estimate in [Where the VM's image comes from](architecture/07-deployment.md#where-the-vms-image-comes-from) is wrong, so say so on [#397](https://github.com/l3a0/ithildin-runtime/issues/397).
5. **Re-apply `main` twice.** Run `gh workflow run infra.yml --repo l3a0/ithildin-runtime --ref main -f paper_vm=true`. The dispatch runs every apply job of the workflow, and shadow's and paper's other applies apply what `main` already holds. Expect paper's VM job's summary to list a `forget` of each of the build's five records, as step 3 of shadow's drill names them, and nothing else. Then dispatch once more, and expect its summary to read "No changes.".
6. **Record** the three runs, the build's time and step 3's read on [#397](https://github.com/l3a0/ithildin-runtime/issues/397), naming the runs and no account.

#### Start paper's VM after the first promotion

Paper's VM reads its release from paper's pin, `release/pin.json` in `ithildin-runtime-paper`, which only the promotion job writes. A VM that finds no pin fails its launch hook's unit with "release pin missing or unreadable", and pages. Its hook then times out after an hour, Auto Scaling ends the VM and starts another, and that one pages too. So a VM started with no pin pages about once an hour, day and night, and about twice an hour between 09:00 and 17:30 New York time on a weekday, when the failed start of paper's services pages as well, until a capacity of 0 is merged and its run applies it. So the pull request that sets `vm_capacity` in `infra/paper/vm/vm.tf` to `1` merges only once the first promotion has written that pin. [PR #540](https://github.com/l3a0/ithildin-runtime/pull/540), which closed [#487](https://github.com/l3a0/ithildin-runtime/issues/487), merged it before the pin existed. [#574](https://github.com/l3a0/ithildin-runtime/issues/574) stops paper's VM and starts it again once the pin is written. The pull request changes the capacity in three places.

1. `vm_capacity` in `infra/paper/vm/vm.tf`.
2. The capacity `infra/paper/vm/tests/paper_vm.tftest.hcl` pins.
3. The value `tests/test_paper_start.py` expects.

The same merge adds paper's session-ready check to `infra/paper`, and `tofu apply (paper)` applies it with no approval, and `tofu apply (paper VM)` starts the VM. The check is due at 09:30 New York time each weekday, so it pages where that job has not brought a VM into service by then. This start is also the second half of paper's VM group rollback drill, whose first half [Check paper's VM after the merge that adds its job](#check-papers-vm-after-the-merge-that-adds-its-job) recorded.

A start after a stop, such as [#574](https://github.com/l3a0/ithildin-runtime/issues/574)'s, finds the session-ready check and its secret already in place. So it takes the steps below without step 2, expects step 3's `tofu apply (paper)` to change nothing under `module.session_ready`, and expects no first page from the new alarm in step 7. Where the stop pulled the kill switch as `vm-stop`, it stays pulled until the last sentence of step 1 under `infra/paper/vm` in [Roll back a bad apply on paper](#roll-back-a-bad-apply-on-paper) clears it.

Until [Give paper its broker key and open its account](#give-paper-its-broker-key-and-open-its-account) has run, paper's journal holds no opening entry and its broker key does not exist. So paper sends no order and no cancel, and several of its stages halt and page in each session. Read each page by its row in [Alarms on the order path](halts-and-drills.md#alarms-on-the-order-path) and the other sections of that page. A page whose reason is that the journal "holds no entry, so there is no book", as a halt words it, or "holds no opening entry", as the daily report words it, or the broker key's `ParameterNotFound`, comes from one of those two causes, and so does a breaker opened on the broker when every key page before it named `ParameterNotFound`. The steps of [Give paper its broker key and open its account](#give-paper-its-broker-key-and-open-its-account) end both.

1. **Check that the promotion wrote paper's pin**, in a tab holding paper's keys, as [Reach the paper account](#reach-the-paper-account) says. Read the pin with `aws s3 cp --profile ithildin-paper --region us-east-1 s3://ithildin-runtime-paper/release/pin.json -`, and expect one line, `{"digest": "sha256:<64 hex digits>"}`. Then list the promotion records with `aws s3 ls --profile ithildin-paper --region us-east-1 s3://ithildin-runtime-paper/release/promotions/`, and expect one named `sha256:<those 64 hex digits>.json`, the pin's whole `digest` value followed by `.json`, because the VM refuses a digest with no promotion record. An error naming `NoSuchKey` or `404`, or no matching record, means no promotion has written the pin, so stop: the merge waits. Outside paper's session hours, [Run the promotion job now](#run-the-promotion-job-now) runs one rather than waiting for the night, and this step reads again once it has passed. A promotion run that passed is no proof, because a nightly run that finds paper already on the digest, or that waits, also ends as a success and writes no pin.
2. **Set the `paper` environment's third secret**, in the same tab. Read the ARN of the destination step 5 of [Set paper up, before the merge that adds its apply job](#set-paper-up-before-the-merge-that-adds-its-apply-job) made, check it is not empty, and only then set it, so a failed read never stores an empty secret:

   ```bash
   arn="$(aws events describe-api-destination --profile ithildin-paper --region us-east-1 --name ithildin-paper-push --query ApiDestinationArn --output text)" && [ -n "$arn" ] && printf '%s' "$arn" | gh secret set PAPER_PUSH_DESTINATION_ARN --env paper --repo l3a0/ithildin-runtime; unset arn
   ```

   An error naming `ResourceNotFoundException` means the destination is gone, so make it again by [Write the session-ready route's address](#write-the-session-ready-routes-address). Then run `gh secret list --env paper --repo l3a0/ithildin-runtime`, and expect three names, `PAPER_PUSH_DESTINATION_ARN` dated today. `tofu apply (paper)` refuses an empty secret, so without it every merge's apply of paper's routes fails from this merge on.
3. **Merge on a weekday evening**, so step 4's job brings a VM into service before the next 09:30 New York time. Expect the merge's `tofu apply (paper)` job to pass, and its summary to list a `create` of each resource under `module.session_ready`, and no `update`, `replace` or `delete`. Its paper VM job runs beside it with no approval, so where `tofu apply (paper)` failed, the VM may start without its check, which then pages at its due time. Fix the cause, which `Refuse an empty secret` names where the secret is missing, then dispatch a run from `main` with `gh workflow run infra.yml --repo l3a0/ithildin-runtime --ref main`, and go on from step 4 with that run once its `tofu apply (paper)` job has passed.
4. **Read paper's VM job**, as step 1 of [Check paper's VM after the merge that adds its job](#check-papers-vm-after-the-merge-that-adds-its-job) says. Expect its summary to list an `update` of `module.vm.aws_autoscaling_group.vm` and nothing else, its `Roll the VM out` step to wait for a VM in service, up to the launch hook's hour, and the job to pass. Where the rollout fails, [Clear a failed VM rollout on paper](#clear-a-failed-vm-rollout-on-paper) says what to do.
5. **Read the group**, in the tab holding paper's keys, with `aws autoscaling describe-auto-scaling-groups --profile ithildin-paper --region us-east-1 --auto-scaling-group-names ithildin-paper-vm --query 'AutoScalingGroups[0].[DesiredCapacity,length(Instances),Instances[0].LifecycleState]' --output text`, and expect `1`, `1` and `InService`.
6. **Read the session-ready check on the next weekday**, after its due time, from the laptop, for that day's New York date. Expect no change to `ALARM` that day, apart from one whose last field holds `"stateReason":"drill:`, which step 8 sets on purpose where it ran that day.

   ```bash
   aws cloudwatch describe-alarm-history --profile ithildin-paper --region us-east-1 --alarm-name ithildin-paper-session-ready-paper --history-item-type StateUpdate --start-date <YYYY-MM-DD>T00:00:00Z --query 'AlarmHistoryItems[].[Timestamp,HistorySummary,HistoryData]' --output text
   ```

7. **Read the schedule alarm** two full hours after that weekday's 09:30 New York due time, from the laptop, which leaves CloudWatch time to read the due hour's 0 and the pulse beside it. CloudWatch evaluates an alarm that spans more than a day once an hour, on data up to the top of the hour, at a minute it does not state. Expect `OK`, and treat any other answer as a failed check. The new alarm may page once after step 3's apply, before the schedule's first pulse, and that page needs no action. `ALARM` means the schedule writes nothing and the alarm will not page again, so the runbook row "The session-ready check's schedule stopped writing" applies, and `None` means the name or the region is wrong. A push through the route is step 8's drill, which [Write the session-ready route's address](#write-the-session-ready-routes-address) also asks for.

   ```bash
   aws cloudwatch describe-alarms --profile ithildin-paper --region us-east-1 --alarm-names ithildin-paper-session-ready-paper-schedule --query 'MetricAlarms[0].StateValue' --output text
   ```

8. **Drill paper's push topic after paper's first session**, once that session's plan is stored, by the five steps of [Drill the push topic](#drill-the-push-topic) with paper's names. In step 5's command and its expected lines, read every `shadow` as `paper`, so the command takes `--environment paper --profile ithildin-paper`, and its lines name the role `ithildin-paper-vm` and parameters under `/ithildin/paper/`. The other steps take `--profile ithildin-paper`, the parameter `/ithildin/paper/heartbeat/push_topic`, the alarm `ithildin-paper-session-ready-paper`, the check `ithildin-paper-paper` and its ntfy integration, and the line `ithildin paper: drill of the push topic through the stored address`. Each push must arrive on paper's own topic and on no other, shadow's and marketlake's included. Record it as [Record a drill](#record-a-drill) says, with `--account paper1 --drill push-topic`, and the outcome and push as the paragraph after shadow's step 5 says, with paper's topic and paper's step 5.
9. **Check the dead-man check after paper's first session**, as [Check the dead-man check after shadow's first session](#check-the-dead-man-check-after-shadows-first-session) says, with `ithildin-paper-paper`. Its first ping resumes it, since step 4 of paper's setup left it paused.
10. **Record** the merge's run, the paper VM job's run, step 5's read and the results of steps 6 to 9 on [#397](https://github.com/l3a0/ithildin-runtime/issues/397), as the second half of paper's VM group rollback drill, naming the runs and no account.

#### Apply paper's VM from main's head

A run of `tofu apply (paper VM)` applies only while its commit is `main`'s head, because its checkout is its own push. A run that starts after a later merge, such as a re-run, would otherwise roll paper's VM back to that push's files. So its step `Refuse a commit that is not main's head` fails the job, before it assumes the role, where `main` moved after the run started, or where GitHub did not answer which commit is `main`'s head. Its error line says which.

The same steps re-run a paper VM job that failed at `Apply` or at its rollout once [Clear a failed build of the VM's image on paper](#clear-a-failed-build-of-the-vms-image-on-paper) or [Clear a failed VM rollout on paper](#clear-a-failed-vm-rollout-on-paper) has cleared the cause.

Paper's VM runs sessions once it starts, and a run of its job refreshes the VM as soon as its apply ends. So a run during a session replaces the VM mid-session. The new VM starts beside the old one, takes over a send stage the old one left unfinished and sends no new order for it, as [Item 3](architecture/07-deployment.md#item-3-when-a-vm-counts-as-gone-and-when-a-vm-fences-itself) says. Its supervisor pages that the machine changed, and a decision that falls due while one VM ends and the other starts can be missed.

1. **Read both commits.** Run `gh api repos/l3a0/ithildin-runtime/commits/main --jq .sha` for `main`'s head, and `gh run view <run id> --repo l3a0/ithildin-runtime --json headSha --jq .headSha` for the run's.
2. **Where they match**, the run is `main`'s head. Where its paper VM job failed, at the head check because GitHub did not say which commit is `main`'s head, or at a later step whose cause is cleared, re-run its failed jobs with "Re-run failed jobs" on the run's page. Where the run lists no jobs, follow step 3.
3. **Where they differ**, the run applies nothing, and a run of `main`'s head carries every earlier change.
   Dispatch a run from `main` with `gh workflow run infra.yml --repo l3a0/ithildin-runtime --ref main -f paper_vm=true`. A dispatch is the usual case, because a merge that changes only `src/` or docs starts no `Infra` run, and one that changes nothing paper's VM reads runs no paper VM job. It runs every apply job of the workflow, and the others apply what `main` already holds. A paper VM job still waiting on a protection rule of `paper-vm` holds the job's concurrency group, which [Remove the reviewer from `paper-vm`](#remove-the-reviewer-from-paper-vm) says how to clear.

The promotion compares paper's host files at the commit of the newest paper VM job that passed with those at the digest's commit, so a job that failed before `Apply` is passed over, and a digest whose host files paper's VM lacks waits or refuses until a run of `main`'s head passes, as [When the promotion job refuses or waits](#when-the-promotion-job-refuses-or-waits) says.

#### Clear a failed VM rollout on paper

Paper's VM job rolls the VM out as shadow's apply job does, so [Clear a failed VM rollout](#clear-a-failed-vm-rollout) holds with paper's names: `tofu apply (paper VM)`, the group `ithildin-paper-vm`, `--profile ithildin-paper`, and a fix or revert the owner merges. Its rollout fails every later paper VM job until the group names the template's newest version, with a VM in service where its capacity is above 0. Two things differ.

1. **A group with no VM.** While the capacity is 0, before paper's VM starts or after a rollback stops it, a change to a file paper's VM reads makes a new launch template version, and the rollout refreshes a group that holds no VM. No run has measured such a refresh, and a refresh that does not move the group to the newest version fails the job. Read the refresh with `aws autoscaling describe-instance-refreshes --profile ithildin-paper --region us-east-1 --auto-scaling-group-name ithildin-paper-vm --query 'InstanceRefreshes[0].[Status,StatusReason]' --output text`. Where it reads `Successful` and the job's check still says the group is not on the newest version, record both on [#397](https://github.com/l3a0/ithildin-runtime/issues/397), because the build assumed a refresh moves an empty group. The group starts no VM at a capacity of 0, so the owner may move it by hand, with `aws autoscaling update-auto-scaling-group --profile ithildin-paper --region us-east-1 --auto-scaling-group-name ithildin-paper-vm --launch-template LaunchTemplateName=ithildin-paper-vm,Version=<the newest version>`, and then apply `main`'s head as [Apply paper's VM from main's head](#apply-papers-vm-from-mains-head) says, expecting its check to pass. Record the hand change on [#397](https://github.com/l3a0/ithildin-runtime/issues/397): the version the group moved from and to, who moved it and when, naming no account.
2. **No re-run of an older run.** A re-run of a run whose commit is no longer `main`'s head refuses, as [Apply paper's VM from main's head](#apply-papers-vm-from-mains-head) says, so step 3 of shadow's section holds without a step of its own.

#### Clear a failed build of the VM's image on paper

Paper bakes its own image in its own account, so [Clear a failed build of the VM's image](#clear-a-failed-build-of-the-vms-image) holds with these changes.

1. The job is `tofu apply (paper VM)`, and the keys are paper's, as [Reach the paper account](#reach-the-paper-account) says.
2. A re-run of the failed job, or a dispatch where its commit is no longer `main`'s head, goes as [Apply paper's VM from main's head](#apply-papers-vm-from-mains-head) says.
3. A grant the VM change role or paper's image build role lacks is changed in `infra/modules/bootstrap/roles.tf` and applied to paper's bootstrap, as [Change a role's grant or the bucket's settings on paper](#change-a-roles-grant-or-the-buckets-settings-on-paper) says.
4. The records a revert leaves are named `ithildin-paper-vm-<key>`.
5. A lock the job leaves is cleared as [Clear a lock a failed apply leaves on paper's VM](#clear-a-lock-a-failed-apply-leaves-on-papers-vm) says.

#### Clear a lock a failed apply leaves on paper's VM

1. Check in [the Infra workflow's runs](https://github.com/l3a0/ithildin-runtime/actions/workflows/infra.yml) that no `tofu apply (paper VM)` job is still running. A job that waits on a protection rule holds no lock.
2. Find the lock's id. A cancelled apply prints none, so take it from the next run's `Plan` error after its five-minute wait, or read the lock file with `aws s3 cp s3://<paper's state bucket>/paper-vm/terraform.tfstate.tflock -` in a tab holding paper's keys. Then run `tofu -chdir=infra/paper/vm init -backend-config=$HOME/.config/ithildin-runtime/paper.tfbackend` and `tofu -chdir=infra/paper/vm force-unlock <lock id>`. A `plan` of `infra/paper/vm` from the laptop takes the two values the job passes: `-var host_commit=$(git log -1 --format=%H -- host/ithildin_host.py host/ithildin_provision.py host/paper/)` and `-var lake_bucket=<marketlake's bucket>`. Any other `host_commit` changes the start-up data, so the plan shows a new launch template version.
3. Where the job's plan summary lists a create of `module.vm.aws_imagebuilder_image.vm[…]`, it may have been building the image, so first act on the build as [Clear a failed build of the VM's image on paper](#clear-a-failed-build-of-the-vms-image-on-paper) says. Then apply `main`'s head as [Apply paper's VM from main's head](#apply-papers-vm-from-mains-head) says.

#### Clear a lock a failed apply leaves on paper

1. Check in [the Infra workflow's runs](https://github.com/l3a0/ithildin-runtime/actions/workflows/infra.yml) that no `tofu apply (paper)` job is still running.
2. Find the lock's id. A cancelled apply prints none, so take it from the next run's `Plan` error after its five-minute wait, or read the lock file with `aws s3 cp s3://<paper's state bucket>/paper/terraform.tfstate.tflock -`. Then run step 8's `init` and `tofu -chdir=infra/paper force-unlock <lock id>`.
3. Re-run the newest push to `main` that started an `Infra` run, never an older one's, with "Re-run failed jobs" on the run's page, which re-runs the failed `tofu apply (paper)` job and any other job of that run that failed. Paper has no deploy that reads the apply, so nothing else needs a re-run. Where that run's `tofu apply (paper VM)` job failed too, it re-runs with the rest, and applies only while the run's commit is `main`'s head, as [Apply paper's VM from main's head](#apply-papers-vm-from-mains-head) says.

#### Roll back a bad apply on paper

A merge's apply, or one the owner runs, can reach paper while orders are working. Where it may have cut execution off, such as where execution pages, a kill switch's pull goes unserved or the dead-man check pages, do these three things before the revert. Where the apply cut the VM's own network, only the dead-man check can page, because it runs outside the VM.

1. **Pull the account's kill switch** with [`ithildin switch pull`](#ithildin-switch-pull---account-a---name-n) and `--name bad-apply`, under [the rule for every pull in these steps](#every-kill-switch-pull-in-these-steps), so no new order goes out where execution still reads it. The command waits up to two minutes for execution, so start step 2 as soon as it prints that the pull was stored, or at once where the pull fails.
2. **Cancel each resting order at the broker's own console.** Do not wait for execution to cancel them.
3. **Look at the open positions.** Closing one is the owner's decision.

Then revert by the bullet for the configuration that changed. Once execution serves again, three steps end the stop. They need a session that is open and not yet at its [cancel cutoff](architecture/06-runtime.md#the-cancel-cutoff), because a pull made at any other time cannot say that execution's cancels are done. So where execution serves again only after that cutoff, leave the switch pulled and take them in the next session.

1. **Pull again under the same name.** Execution may never have heard the first pull, and an order cancelled at the console with no pull served matches nothing in the journal, so each read of the account halts. The second pull's pass looks up each such order and settles it, and cancels any that reached the broker after step 2. It may page that a cancel was refused for an order already cancelled at the console, so go by the command's own line.
2. **Read `ithildin status --account <a>`**, and settle each halt it lists while the switch still stands.
3. **Clear the name** with [`ithildin switch clear`](#ithildin-switch-clear---account-a---name-n---reason-why), only once that pull's line says execution's cancels are done, and only once the send of each decision already due has ended, because a send still running goes on once the switch is clear and can submit a pair's second leg alone. The second rule of [Every kill switch pull in these steps](#every-kill-switch-pull-in-these-steps) says how to tell, and what to do where the line names the console again. On paper a clear by name also waits until the owner has read a passing record of the `named-pulls` drill, as that section says. Trading resumes once no other entry stands in the switch, and the owner clears `unnamed`, which a switch written by hand leaves.

The bullets say how to revert each configuration.

- **`infra/paper`:** revert the merge that changed it, in a pull request, and the revert's merge applies the earlier configuration. Rules only grow on paper as on shadow, so a revert that drops a rule or a queue from `infra/paper/routes.json` stops at the job's step `Refuse a plan that removes or disables a queue, rule, target or queue policy`, before the apply. So in the revert's pull request, restore `infra/shadow/routes.json` and `infra/paper/routes.json` from the commit the revert undoes, with `git checkout <that commit> -- infra/shadow/routes.json infra/paper/routes.json`, because one table writes both files and a revert drops the rule from both, then run `uv run python -m tests.support.environment_routes_file`, which keeps every rule each file holds and adds any the reverted table needs.
- **`infra/paper/vm`:** each rollback is a pull request the owner merges, whose `tofu apply (paper VM)` run applies it, as [Apply paper's VM from main's head](#apply-papers-vm-from-mains-head) says.
  1. **Stop paper's VM**, which leaves nothing on the platform to cancel an order until a VM runs again. So where one of paper's sessions is open, do two things before the merge. Pull the account's kill switch with `--name vm-stop`, under [the rule for every pull in these steps](#every-kill-switch-pull-in-these-steps), and go on only once the pull's line says execution's cancels are done, or the broker's own console shows no open order. Then look at the open positions there, because a leg left alone stays alone, and closing one is the owner's decision. Stop the VM by setting `vm_capacity` in `infra/paper/vm/vm.tf` to `0`, with the capacity `infra/paper/vm/tests/paper_vm.tftest.hcl` pins and the value `tests/test_paper_start.py` expects. The group ends its VM and starts none. Paper's session-ready check stays, so it pages at each weekday's due time until a VM runs again. Where a VM has pinged the dead-man check before, that check also pages once when it goes down. Expect these pages while paper is stopped, and no other page about an order, because what sends those pages is stopped too. A promotion still moves paper's pin while the VM is stopped and `vm-stop` stands, so the VM comes back on the release the pin names by then. Where it must come back on the release it left, the owner pauses promotion with [`ithildin promotion pause`](#ithildin-promotion-pause---reason-why) before the merge, and lifts the pause with [`ithildin promotion resume`](#ithildin-promotion-resume) once a VM runs, where that command's first rule allows. Where `vm-stop` was pulled, pull again under the same name once a VM runs in an open session, and clear it by the second rule of [Every kill switch pull in these steps](#every-kill-switch-pull-in-these-steps), which waits for that pull's line and for a send still running.
  2. **Undo a bad launch template**, or a bad change to a file paper's VM reads, by a revert merged as a pull request. Where it puts orders at risk while one of paper's sessions is open, first pull the account's kill switch with `--name bad-apply`, under [the rule for every pull in these steps](#every-kill-switch-pull-in-these-steps), and merge only once the switch stands pulled and either the pull's line says execution's cancels are done or the broker's own console shows no open order. Its run makes a newer template version and refreshes the VM to it, and a revert of an image's pins finds the earlier image by its key, as the bullet on shadow's VM in [Roll back a bad apply on shadow](#roll-back-a-bad-apply-on-shadow) says.

  The job's step `Read what the plan does to the VM` refuses any plan that deletes, replaces or forgets the VM's network, template or group, as on shadow, so a revert of the pull request that added paper's VM is no rollback. Retiring paper's VM is a change made forward, which carries its own steps.
- **`infra/paper/bootstrap` and `infra/paper/bucket`:** revert the bad change in a pull request, and once it merges, run that configuration's `init` and `apply` again from `main`, from the laptop, as [Change a role's grant or the bucket's settings on paper](#change-a-roles-grant-or-the-buckets-settings-on-paper) says, and stop at step 2 of [Check a plan before an apply](#check-a-plan-before-an-apply) on a destroy the revert does not mean. A revert of a change under `infra/modules/bootstrap` or `infra/modules/bucket` reaches both environments, so it is applied to shadow's configuration too, as shadow's [Roll back a bad apply on shadow](#roll-back-a-bad-apply-on-shadow) says, and then to paper's. Where the change created a protected store, the revert detaches it instead of destroying it, as [Roll a change to a protected store back and forward](#roll-a-change-to-a-protected-store-back-and-forward) says. The same two cases of a restart switch differ as on shadow: a revert that removes the switches waits for the VMs, and for a session on the revert's digest, as [Before the merge that adds the switches](#before-the-merge-that-adds-the-switches) says. After one that puts back a switch or its read, start what stayed halted or down, as [When a switch cannot be read](#when-a-switch-cannot-be-read) says.

#### Drill paper's rollback

Run this once, after the merge that adds `tofu apply (paper)` and before the pull request under [#397](https://github.com/l3a0/ithildin-runtime/issues/397) that adds paper's VM group merges, which starts paper's sessions, and record the result on [#397](https://github.com/l3a0/ithildin-runtime/issues/397). It is [Drill shadow's rollback](#drill-shadows-rollback) with paper's names, and runs in a tab holding paper's keys.

1. Merge a pull request that changes how long paper's queues keep a message from 86400 to 86401 seconds, in `infra/paper/main.tf`'s `message_retention_seconds` and the 86400 that `infra/paper/tests/paper.tftest.hcl` pins. It changes nothing under `src/`.
2. Check that the merge's `Infra` run ran its `tofu apply (paper)` job and that its summary lists an `update` of `module.routes.aws_sqs_queue.this[…]`, then read `aws sqs get-queue-attributes --queue-url $(aws sqs get-queue-url --queue-name ithildin-paper-data --query QueueUrl --output text) --attribute-names MessageRetentionPeriod` and expect 86401.
3. Merge the revert of that pull request, and expect step 2's job to have run again and its read to show 86400.
4. Check that the job's guard refuses a plan that removes a rule. In a checkout of `main`, after step 8's `init` of [Set paper up, before the merge that adds its apply job](#set-paper-up-before-the-merge-that-adds-its-apply-job), delete one rule from `infra/paper/routes.json`, run `tofu -chdir=infra/paper plan -out=<plan file>` and then `tofu -chdir=infra/paper show -json <plan file> | python3 infra/ci/refuse_route_deletes.py --environment paper`, and expect exit 1 with the guard's message. Restore the file with `git checkout -- infra/paper/routes.json`, run `uv run python -m tests.support.environment_routes_file`, plan and pipe again, and expect "the plan deletes, replaces and disables no queue, rule, target or queue policy". Delete the plan file, which holds the account's ARNs.
5. Check the backstop. The apply role trusts only GitHub's token, so ask IAM's policy simulator as the owner's role, after step 2's `init` of `infra/paper/bootstrap` in the same checkout: `aws iam simulate-principal-policy --policy-source-arn $(tofu -chdir=infra/paper/bootstrap output -raw apply_role_arn) --action-names events:DeleteRule events:RemoveTargets events:DisableRule sqs:DeleteQueue --resource-arns <a rule's ARN> <a queue's ARN> --query 'EvaluationResults[].[EvalActionName,EvalDecision]' --output text`, with the ARNs from `aws events list-rules --name-prefix ithildin-paper-data` and `aws sqs get-queue-attributes --queue-url <the data queue's URL> --attribute-names QueueArn`, and expect `explicitDeny` for each.
6. End paper's keys, as [Reach the paper account](#reach-the-paper-account) says.

#### Drill paper's budget alarm

Paper's budget alarm emails when the account's actual cost for the month passes 75 US dollars, and until that email has arrived once, nothing shows the alarm reaches the owner. Run this drill at most once a month, once the month's spend has passed 0.01 US dollars, until a record on [#427](https://github.com/l3a0/ithildin-runtime/issues/427) states a pass, and record each run there, as [How a drill counts toward a gate](halts-and-drills.md#how-a-drill-counts-toward-a-gate) says. The record names the row "Paper's actual cost for the month, counted before AWS credits, passes its budget of 75 US dollars" in [Alarms on operations](halts-and-drills.md#alarms-on-operations), the commit of `main` the applies ran from, the outcome, and who saw the email and when. The issue is public, so the record names no address, account id, ARN or queue URL.

Follow [Drill the budget alarm](#drill-the-budget-alarm) with six changes.

1. **The budget and the keys.** The budget is `ithildin-paper-monthly`, in the paper account, so each `--account-id` names paper's. Every command runs in a tab holding paper's keys, as [Reach the paper account](#reach-the-paper-account) says.
2. **The `init` and the `apply`.** They are step 2's of [Set paper up, before the merge that adds its apply job](#set-paper-up-before-the-merge-that-adds-its-apply-job), run from the repository's root in a checkout of `main`'s head, pulled just before the `apply` that lowers the limit, as that step runs them, with any check it runs before its `apply`. Read the push destination's ARN as step 1 of [Turn paper's promotion job on](#turn-papers-promotion-job-on) reads it, run step 2's `init`, then run `tofu -chdir=infra/paper/bootstrap apply -var state_bucket=<paper's state bucket> -var lake_bucket=<marketlake's bucket> -var push_destination_arn=<the ARN> -var budget_limit=0.01`, adding each `adopt_*` variable sub-step 1 of step 2 added. `state_bucket`, `lake_bucket` and `push_destination_arn` have no default, so an `apply` that leaves one out stops at a prompt for its value. Give every value on the command line. If OpenTofu asks for a variable's value, stop it with Ctrl-C and run the command again with the missing `-var`. Run both of the drill's applies from this checkout, pull nothing between them, and apply nothing else to paper's bootstrap until the limit reads 75 again. Any other apply passes no `budget_limit`, so it puts the limit back to 75 and ends the drill for that month, and the record says so. After each `apply`, check that `ithildin-paper-alarms` still has its confirmed subscription, as the end of paper's setup says. Paper's bootstrap has called `infra/modules/bootstrap` from the start, so shadow's check for `moved.tf` has no place here.
3. **Each `apply` changes the budget's limit alone.** Expect each plan to update `module.bootstrap.aws_budgets_budget.monthly` in place, changing its `limit_amount` and nothing else, and to read `0 to add, 1 to change, 0 to destroy`. Answer no to any other plan. A wrong value on the command line shows as a change to a role's grant or a route, so check the values, correct a wrong one and run the `apply` again. A difference the values do not explain means `main` and paper's account disagree. At the `apply` that lowers the limit, the drill has not started, and it starts again from the general drill's step 1 once they agree. At the put-back, the limit has not gone back to 75, so this run has failed under the general drill's step 4, and the record summarises the difference the plan showed and names the limit read back. Either way, bring paper's account in line with `main` by [Change a role's grant or the bucket's settings on paper](#change-a-roles-grant-or-the-buckets-settings-on-paper), whose `apply` passes no `budget_limit` and so puts the limit back to 75.
4. **The limit put back reads 75**, which AWS prints as `75.0`. The `apply` that puts it back is change 2's `apply` without `-var budget_limit=0.01`. A limit left below 75 spends each month's one email on that month's first spend, until it reads 75 again and a new month starts, as the general drill's last paragraph says.
5. **Only AWS Budgets' own email counts.** `ithildin-paper-alarms` also carries the promotion check's email, as [Which accounts send the email](architecture/07-deployment.md#which-accounts-send-the-email) says. So the drill counts only the message from AWS Budgets that names `ithildin-paper-monthly`. Any other email on the topic during the wait neither passes nor fails the drill.
6. **Each `apply` runs on keys exported just before it.** The email can take up to a day, and the keys `aws configure export-credentials` gives expire long before that. So before the `apply` that puts the limit back, sign in again with `aws login --profile ithildin-owner` where the sign-in has lapsed, export paper's keys again, and check that `aws sts get-caller-identity --query Account --output text` prints the paper account. A put-back that fails on expired keys leaves the limit at 0.01, which spends next month's one email on that month's first spend.

AWS Budgets emails on actual spend once per budget per month, so the drill leaves the alarm unable to email for the rest of the month it runs in, and the record says so. End paper's keys when done, as [Reach the paper account](#reach-the-paper-account) says.

#### Turn paper's promotion job on

Paper's pin is written only by the promotion job, `.github/workflows/promote.yml`, which runs `scripts/promote_paper.py` on a schedule each night, or when the owner dispatches it as [Run the promotion job now](#run-the-promotion-job-now) says. The job writes the release shadow's pin names to paper, without waiting for a shadow session on it. No paper session can run before its first promotion. [Environment rule 1](architecture/07-deployment.md#the-rules-that-keep-the-environments-apart) says why each step is there, and the script's docstring lists them. Run these steps once, in this order, on the day of the merge that adds the job, after [Set paper up, before the merge that adds its apply job](#set-paper-up-before-the-merge-that-adds-its-apply-job).

1. **Apply paper's bootstrap**, from the build's branch, in a tab holding paper's keys, as [Reach the paper account](#reach-the-paper-account) says. It adds the promotion role, `ithildin-paper-promotion`, and the promotion check.
   1. Read the push destination's ARN, with `aws events describe-api-destination --name ithildin-paper-push --query ApiDestinationArn --output text`.
   2. Run step 2's `init` of paper's setup, then `tofu -chdir=infra/paper/bootstrap apply -var state_bucket=<paper's state bucket> -var lake_bucket=<marketlake's bucket> -var push_destination_arn=<the ARN>`. Expect the plan to add the role and its policy, the route's role and policy, five alarms, five rules and their targets, a dead-letter queue and its policy, and the two lists each role's policies are held to, and to change the alarm topic's policy alone. Answer no to anything else.
   3. Keep `tofu -chdir=infra/paper/bootstrap output -raw promotion_role_arn` for steps 2 and 3.
2. **Admit the role to shadow's bucket**, in a tab holding shadow's keys, as [Reach the shadow account](#reach-the-shadow-account) says. S3 refuses a policy that names a role that does not exist, so this follows step 1.
   1. Write `~/.config/ithildin-runtime/shadow-bucket.tfvars` holding the one line `promotion_principal_arns = ["<the role's ARN>"]`. It names paper's account, so it stays out of every tracked file.
   2. Run step 4's `init` of shadow's [Set it up, before the merge that adds it](#set-it-up-before-the-merge-that-adds-it-1), then `tofu -chdir=infra/shadow/bucket apply -var-file=$HOME/.config/ithildin-runtime/shadow-bucket.tfvars`. Expect the bucket's policy alone to change, adding the role to the principals it admits and the two statements `LetPapersPromotionList` and `LetPapersPromotionRead`.
3. **Set up the `paper-promotion` GitHub environment.** From the build's branch, run `scripts/setup-repo.sh l3a0/ithildin-runtime`, which creates it, limited to `main` with no reviewer, and applies the branch's copy of `main`'s ruleset, whose admin bypass holds on pull requests only, so GitHub refuses a push straight to `main`. The ruleset names `main` as well as the default branch. Once this repository holds `paper-vm`'s setup, the script makes `paper-vm` after `paper-promotion`, limited to `main` with no reviewer. Check the ruleset took with `gh api repos/l3a0/ithildin-runtime/rulesets/$(gh api repos/l3a0/ithildin-runtime/rulesets --jq '.[] | select(.name == "Default") | .id') --jq '.current_user_can_bypass, (.conditions.ref_name.include | join(" "))'`, which prints `pull_requests_only` and then `~DEFAULT_BRANCH refs/heads/main`. Then set its one secret, the role's ARN from step 1, with `gh secret set AWS_PAPER_PROMOTION_ROLE_ARN --env paper-promotion --repo l3a0/ithildin-runtime`, which asks for the value.
4. **Merge the pull request that adds the job**, then end both tabs' keys.

The promotion check's silence alarm reads no report until the job's first run that reaches its steps, so it pages once between step 1 and that run. Expect that page, and a later one means the job is not running. The expected page can hide a job that never runs, so a day after the merge, in a tab holding paper's keys, check that the alarm reads `OK` with `aws cloudwatch describe-alarms --alarm-names ithildin-paper-promotion-silent --query 'MetricAlarms[0].StateValue' --output text`. After the merge, run step 1's `init` and `plan` of paper's bootstrap in a checkout of `main`, with the same variables, and step 2's `plan` of shadow's bucket, and expect no changes, because both were applied from a branch. The first night then shows `10 of 10 steps passed` in [the Promote workflow's runs](https://github.com/l3a0/ithildin-runtime/actions/workflows/promote.yml). After a promotion, the later slots of the night print `Paper's pin already names the digest`, with the digest, which is also normal. After shadow is rolled back by hand, from the next run, each run where paper's pin names the digest shadow left prints `Paper's pin names a digest shadow deployed after this one or at the same instant, so paper keeps it`, and pages nothing, so check paper's pin as the end of [Roll shadow back](#roll-shadow-back) says.

#### Let the promotion job read shadow's pin

The promotion job takes the digest shadow's pin names, so its role reads that one key of shadow's bucket. A read across accounts needs both the role's grant and the bucket's, so both applies come before the merge of the pull request for [#693](https://github.com/l3a0/ithildin-runtime/issues/693) that adds the read. Until both land, each run refuses at step 1 under `read-failed`, pages, and changes no pin. The owner runs these steps once, from that pull request's branch with `main` merged into it, so the applies undo nothing `main` holds. Each apply saves its plan, checks it and applies the saved plan, as [Check a plan before an apply](#check-a-plan-before-an-apply) says, never with a bare `apply`.

1. In a tab holding paper's keys, run the `init` of `infra/paper/bootstrap` that [Change a role's grant or the bucket's settings on paper](#change-a-roles-grant-or-the-buckets-settings-on-paper) gives, and steps 1 to 4 of [Check a plan before an apply](#check-a-plan-before-an-apply) on that root. Expect the plan to change only the promotion role's policy, adding shadow's `release/pin.json` to the statement now named `ReadTheSourcesPinAndDeployAndBlockRecords`, and the words of the `check-failed` page, which now name shadow's pin. A plan that changes anything else stops the step at step 2 of that section, with nothing applied.
2. In a tab holding shadow's keys, run the `init` of `infra/shadow/bucket` that shadow's setup gives, and the same four steps on that root, with `-var-file=$HOME/.config/ithildin-runtime/shadow-bucket.tfvars` on the plan, without which it removes paper's promotion reads. Expect the bucket's policy alone to change, adding `release/pin.json` to `LetPapersPromotionRead`. The store check refuses that change and names it, as it names every change to the bucket's policy, and this one is a read grant, so ask the owner in chat, naming paper's promotion role and `LetPapersPromotionRead`, and only on the owner's yes give it the `--override` that section describes, naming [PR #695](https://github.com/l3a0/ithildin-runtime/pull/695).
3. Record each apply made with an override as a dated line on [#693](https://github.com/l3a0/ithildin-runtime/issues/693), as step 5 of [Check a plan before an apply](#check-a-plan-before-an-apply) says.
4. Merge the pull request. In a checkout of `main`, run step 1's `init` and `plan` of paper's bootstrap and step 2's `init` and `plan` of shadow's bucket again, with the same variables, and expect no changes, because both were applied from a branch. Then end both tabs' keys. The next night's run then passes its first step, `shadow names a digest`.

#### Give paper the samples' permissions

Paper's promotion job and paper's supervisor read the two records of a registered sample, as [The two records of a sample](architecture/08-crosscutting-concepts.md#the-two-records-of-a-sample) says, and the supervisor writes a sample's end. The promotion job also stops reading three things it no longer uses: shadow's run halts, its decisions' results and its drill records. The owner makes both changes once, straight after the merge of [PR #924](https://github.com/l3a0/ithildin-runtime/pull/924), in the two applies below.

Until the applies land, promotion goes on as before, because a grant the job no longer uses changes nothing. Once a sample has opened, a promotion job without the new grant still gives paper each release, and pages under `read-failed` each time.

The drift check runs every 15 minutes and compares `main` with each account. So expect it to page once on paper and once on shadow between the merge and the applies.

1. **Apply paper's bootstrap.** In a checkout of `main`, in a tab holding paper's keys, run the `init` of `infra/paper/bootstrap` that [Change a role's grant or the bucket's settings on paper](#change-a-roles-grant-or-the-buckets-settings-on-paper) gives, and steps 1 to 4 of [Check a plan before an apply](#check-a-plan-before-an-apply). Expect the plan to change two role policies, one alarm and one EventBridge target in place, and nothing else. Stop at step 2 of that section, with nothing applied, on any other change.
   - The promotion role gains `ReadTheSamplesRecords`, which reads `opened.json` and `ended.json` of each sample under `accounts/paper1/samples/`.
   - The promotion role loses `ReadTheSourcesDrillRecords`, and `ReadTheSourcesSessions` no longer reads shadow's `halt.json`, nor any `result.json` but the replay comparison's.
   - The supervisor's role gains the same `ReadTheSamplesRecords`, and `CreateASamplesEnd`, which writes `ended.json` there and no other file.
   - The alarm `ithildin-paper-promotion-read-failed` changes its description, and the target `aws_cloudwatch_event_target.promotion["read-failed"]` changes the words its push sends in the same way. Neither names healthchecks.io any more, and both say that an unread sample's record holds no release back.
2. **Check paper's alarm topic** still has its subscription, with `aws sns list-subscriptions-by-topic --topic-arn <paper's alarm topic ARN>`, and expect one confirmed email subscription. Then end paper's keys.
3. **Apply shadow's bucket.** In a tab holding shadow's keys, run the `init` of `infra/shadow/bucket` that shadow's setup gives, and the same four steps on that root, with `-var-file=$HOME/.config/ithildin-runtime/shadow-bucket.tfvars` on the plan, without which it removes all of paper's promotion reads. Expect the bucket's policy alone to change, with `LetPapersPromotionRead` losing the same reads the promotion role loses in step 1. The store check refuses that change and names it, as it names every change to the bucket's policy. Taking a read away weakens no protection of the store, so it passes on the owner's yes with the `--override` that section describes, naming [PR #924](https://github.com/l3a0/ithildin-runtime/pull/924). Record the override as a dated line on [#910](https://github.com/l3a0/ithildin-runtime/issues/910), as step 5 of that section says. Then end shadow's keys.
4. **Run the drift check** with `gh workflow run drift.yml --repo l3a0/ithildin-runtime`, and expect `Drift check of paper: pass: compared` and the same line for shadow in its summary.
5. **Delete the key the job no longer reads.** Run `gh secret delete HEALTHCHECKS_READ_KEY --env paper-promotion --repo l3a0/ithildin-runtime`. Then, in marketlake's healthchecks.io project, under API Access on the Settings page, revoke the key in the row labelled `API key (read-only)`. Leave the row labelled `Ping key`, which marketlake's pings use.

Shadow's bootstrap calls the same module as paper's and changes nothing, because no registered sample runs there and no promotion reads from it.

#### Keep a sample's two records as written

The bucket's policy refuses every principal a rewrite or a delete of `opened.json` and `ended.json`, as [What the bucket's policy refuses, and to whom](architecture/07-deployment.md#what-the-buckets-policy-refuses-and-to-whom) says. The owner applies it by hand, once, straight after the merge of the pull request for [#914](https://github.com/l3a0/ithildin-runtime/issues/914) and before the first sample opens. The drift check compares `main` with each account every 15 minutes, so expect it to page once on paper and once on shadow until the applies land.

1. **Apply paper's bucket.** In a checkout of `main`, in a tab holding paper's keys, run the `init` of `infra/paper/bucket` that [Change a role's grant or the bucket's settings on paper](#change-a-roles-grant-or-the-buckets-settings-on-paper) gives, and steps 1 to 4 of [Check a plan before an apply](#check-a-plan-before-an-apply). Expect the bucket's policy alone to change, with `accounts/*/samples/*` added to `RefuseCreateOnlyWritesWithoutIfNoneMatch` and to `RefuseCreateOnlyDeletes`. The store check refuses that change and names it, as it names every change to the bucket's policy. Two refusals added weaken no protection of the store, so it passes on the owner's yes with the `--override` that section describes. Record the override as a dated line on [#914](https://github.com/l3a0/ithildin-runtime/issues/914), as step 5 of that section says.
2. **Read the policy back** and expect `2`, one for each refusal that names the prefix:

   ```bash
   aws s3api get-bucket-policy --profile ithildin-paper --region us-east-1 --bucket ithildin-runtime-paper --query Policy --output text | grep -o 'accounts/\*/samples/\*' | wc -l
   ```

   Then end paper's keys.

3. **Apply shadow's bucket** the same way from a tab holding shadow's keys, on `infra/shadow/bucket`, with `-var-file=$HOME/.config/ithildin-runtime/shadow-bucket.tfvars` on the plan, without which it removes all of paper's promotion reads. Expect the same two additions and nothing else. No sample runs on shadow, and the module is one for every environment. Then end shadow's keys.
4. **Run the drift check** with `gh workflow run drift.yml --repo l3a0/ithildin-runtime`, and expect `pass: compared` for paper and for shadow in its summary.

Test's bucket takes the same policy from the merge's own `tofu apply (test)` job.

#### Run the promotion job now

The promotion job runs on its own each night from 23:00 UTC. Dispatch it by hand to try a fix to the promotion, or to give paper a release it is waiting for, without waiting for the night. A dispatch takes no input, so it promotes only what a night's run would, once every check passes, which is the digest shadow's pin names. The owner dispatches it. No agent session does, the operator's included, because agents run on the owner's login and nothing but this instruction stops them.

1. **Check the time.** A run promotes nothing between 09:00 and 17:30 New York time on a weekday, the span from the host's session timer to its stop timer. A dispatch that starts inside it fails with "inside paper's session hours". One that starts just before 09:00 and reaches its record or pin write after it waits, writes nothing more, and leaves the promotion to the night.
2. **Dispatch it** from the laptop:

   ```bash
   gh workflow run promote.yml --repo l3a0/ithildin-runtime --ref main
   ```

3. **Watch the run.** Step 2 prints the run's address, which ends in its id. Where it prints none, list the dispatch with `gh run list --repo l3a0/ithildin-runtime --workflow promote.yml --event workflow_dispatch --limit 1`. Follow it with `gh run watch <its id> --repo l3a0/ithildin-runtime --exit-status`. Runs take turns, and GitHub keeps one run waiting, so a slot that starts while the dispatch waits can replace it and do the same work. A dispatch that ends `cancelled` before its first step ran was replaced that way, so list again without `--event` and watch the newest run. One cancelled after 30 minutes hit the job's time limit instead.
4. **Read what it printed**, as [When the promotion job refuses or waits](#when-the-promotion-job-refuses-or-waits) says. A run that passed is no proof paper took a digest, because a run that finds paper already on it, or that waits, also passes and writes no pin. Where the pin matters, read it as step 1 of [Start paper's VM after the first promotion](#start-papers-vm-after-the-first-promotion) says.

#### When the promotion job refuses or waits

The job prints `pass` for each step that passed. A step that refuses gets one `::error::` line naming its number, the reason the page names, what it requires and why it refused, such as `step 8 of 10 refused, for blocked. It requires that neither shadow's bucket nor paper's blocks the digest, and no pause on promotion stands, but a rollback blocked the digest in ithildin-runtime-paper's bucket.` A step that waits prints `waits` in the same form and pages nothing. It prints nothing the AWS CLI or `gh` printed, so a line names the step and never the account.

A refusal pages by email and push under its reason, with the alarm `ithildin-paper-promotion-<reason>`, when the first one arrives. The alarm stays set while refusals under that reason keep coming within ten hours, so a refusal that repeats all night pages once, and one that comes after ten quiet hours pages again. The day between nights is only a little over ten hours, and a late last run can fill it. So a refusal that repeats the next night, or a new refusal under the same reason, may not page at all while the alarm stays set. Each day after a page, until the list comes back empty, list the alarms still set with `aws cloudwatch describe-alarms --alarm-name-prefix ithildin-paper-promotion- --state-value ALARM --query 'MetricAlarms[].AlarmName' --output text` in a tab holding paper's keys, and while any is set, read [the Promote workflow's runs](https://github.com/l3a0/ithildin-runtime/actions/workflows/promote.yml). A silence of 38 hours pages under `ithildin-paper-promotion-silent`, once however many days the silence lasts. GitHub also emails a notice of each failed run to the account that last changed the workflow's schedule, so a refusal can arrive both ways. Paper keeps its pin through every refusal but a failed pin write. A run is safe to repeat, so "Re-run failed jobs" on the run's page, or the next slot, runs the same steps again. A re-run promotes only while `main` has not moved since its run started. After a merge it stops with the line that its commit is not `main`'s head, and the next slot runs from the head.

**Table:** What each refusal and wait of the promotion job asks

| The step, or what the job's line says it requires | Reason | What it means | What to do |
| --- | --- | --- | --- |
| `Refuse an empty secret` | none, so the silence alarm pages | The `paper-promotion` environment lacks a secret | Set it as step 3 of [Turn paper's promotion job on](#turn-papers-promotion-job-on) says |
| `configure-aws-credentials` | none, so the silence alarm pages | The promotion role's trust does not name `promote.yml` on `main` in `paper-promotion` | Apply paper's bootstrap from `main`, as [Change a role's grant or the bucket's settings on paper](#change-a-roles-grant-or-the-buckets-settings-on-paper) says |
| "inside paper's session hours", failed | none | A dispatch reached the job's check between 09:00 and 17:30 New York time on a weekday | Nothing. Dispatch it again after 17:30, as [Run the promotion job now](#run-the-promotion-job-now) says, or let the night's slots run |
| "this scheduled run started inside paper's session hours", passed | none. It reports nothing, so a night of only such runs can end in the silence page. `gh run view <its id> --repo l3a0/ithildin-runtime` shows the line | GitHub started a scheduled slot late, inside session hours, or a person re-ran a scheduled run there | Nothing. The next night's slots run as usual |
| step 9 or 10, waits, "paper's session hours began while the run read" | none | The run started before 09:00 New York time on a weekday and reached its record or pin write after it | Nothing. Where step 9's record was written and step 10 waited, the next run outside session hours goes on from the record |
| `Refuse a commit that is not main's head`, or "the run's commit is not main's head" | none | A merge landed after the run started, or GitHub did not answer which commit is `main`'s head | Nothing. The next slot runs from `main`'s head, and the silence alarm pages if none does for 38 hours |
| no run in [the Promote workflow's runs](https://github.com/l3a0/ithildin-runtime/actions/workflows/promote.yml) for 38 hours | none, so the silence alarm pages | GitHub dropped every slot, or started every slot of a night late inside paper's session hours, where its runs can appear only after the page, turned the schedule off after 60 days with no activity in the repository, or the workflow is disabled | `gh workflow list --all --repo l3a0/ithildin-runtime` shows whether `Promote` is turned off. Where it is, run `gh workflow enable promote.yml --repo l3a0/ithildin-runtime`. Otherwise the next night's slots run as usual |
| shadow names a digest | `check-failed` | Shadow's pin is missing or names no `sha256:` digest. Only the deploy job and a rollback write it | Tell the owner. Read shadow's pin with `aws s3 cp s3://ithildin-runtime-shadow/release/pin.json - --profile ithildin-shadow`, and the newest `Publish` run on `main`, whose `deploy` job writes it |
| paper has not taken the digest yet | `check-failed` | Paper's pin names no digest, or paper's promotion record of this digest names another digest, or shadow's deploy record of either digest is missing, names another digest or names no time. A pin or a record written by hand leaves the first two. Shadow's VM runs a digest only with a deploy record or a promotion record in shadow's bucket, and deploy records cannot be rewritten or deleted, so a missing deploy record of either digest means a record or a pin was written by hand | Tell the owner, and read paper's pin and records as [Roll paper back](#roll-paper-back) says |
| no comparison shadow stored on the digest differs, waits | none | A session shadow ran on the digest since its deploy has a comparison that differs, was not compared, names another release or cannot be read, or, in a session that stopped, one that halted, as [the row on a comparison that halts](halts-and-drills.md#alarms-on-strategy-samples) says, or was never stored. The comparison pages each of these but one never stored, which shadow's next run pages as [a session with no result](halts-and-drills.md#alarms-on-strategy-samples). A line ending "comparison is not one this checkout reads" means the comparison's format changed, and it waits on every later session too, with no page, so tell the owner | Read shadow's session, as [From an alarm to a command](#from-an-alarm-to-a-command) says for the alarm it raised. The digest is held for as long as shadow keeps it, and a later session on it that matches does not release it. The owner's next merge builds a new digest, which the next run promotes |
| no comparison shadow stored on the digest differs, refused | `check-failed` | A shadow session since the digest's deploy has a plan and a stop that name different releases, or a comparison that names a decision its plan does not. The supervisor writes neither, since it writes the stop from the plan | Read that session's `plan.json`, `stop.json` and comparison under `runs/shadow/<run>/` in shadow's bucket, as [From an alarm to a command](#from-an-alarm-to-a-command) says, and tell the owner |
| no comparison shadow stored on the digest differs, refused | `read-failed` | A shadow session since the digest's deploy stored a stop naming the digest, or a decision, and no plan, or its stop was listed and is gone. The supervisor writes the plan before anything else, so a re-run finds the same | Read that session's folder under `runs/shadow/<run>/` in shadow's bucket, as [From an alarm to a command](#from-an-alarm-to-a-command) says, and tell the owner |
| any step that refuses for `read-failed` | `read-failed` | S3 or GitHub refused or failed a read | Re-run once. A line ending "is not one this checkout reads" means a record's format changed, so tell the owner. A line saying a session has a stop record and no plan, or that a stop record was listed and is gone, means a record in shadow's bucket was written or removed by hand, since a session writes its stop record after its plan, so tell the owner. A second failure of a GitHub read means GitHub is down or `promote.yml`'s token permissions changed. A line saying GitHub answered with what is not JSON, or a commit read that keeps failing on a commit GitHub does not hold, means `gh`'s output changed or a record names a commit by hand, so tell the owner. A line from the step that compares paper's VM's host files names `git`, GitHub's runs or GitHub's jobs. One saying GitHub's API did not answer a read of `infra.yml`'s runs or of a run's jobs is a failed GitHub read, as above. One saying git could not compare two commits, or could not say whether one is on `main`'s history or follows another, means `promote.yml`'s checkout lacks a commit, such as after its `fetch-depth: 0` was removed, or a deploy record names a commit that is not on `main`, so tell the owner. One saying the digest's commit is not a commit id means shadow's deploy record names something other than a full commit id, so tell the owner. One saying GitHub's answer holds no list of `infra.yml`'s runs, that a run's jobs cannot be read, that GitHub gave a run no commit or a job no attempt number, that a run or a job has a status the step cannot read, or a jobs list other than its count, or that a finished run lists `paper VM inputs` with no paper VM job, means GitHub's answer changed shape, so tell the owner. A line saying a finished run lists no jobs names how the run concluded. Open that run's page on GitHub. Where the page lists no jobs either, as for a run cancelled before its jobs started or one GitHub could not start, the run changed nothing on paper's VM, and the step stops at it every slot until a newer paper VM job passes. Clear the cause the page names, through a pull request the owner merges where it lies in `infra.yml`, then apply paper's VM from `main`'s head, as [Apply paper's VM from main's head](#apply-papers-vm-from-mains-head) says. Where the page shows jobs, GitHub's answer lost them, so tell the owner. Any other second failure means the role's grant or a bucket's policy changed |
| the run's last line, "a record in paper's bucket could not be read and needs the owner" | `read-failed` | Paper took the release. A sample's record on paper could not be read, so the job counted that sample as open and recorded a replay owed for it. The public log names no sample. The release's promotion record does, where its name could be read. The next run finds paper on the release and reports nothing, so the alarm clears | Do nothing to the release. Read the promotion record's `replay_owed` with `aws s3 cp --profile ithildin-paper --region us-east-1 s3://ithildin-runtime-paper/release/promotions/<digest>.json -`, where `<digest>` is the whole `sha256:` value in the line above that one, without its full stop. Each entry names a sample and says why it counted as open. An earlier run may have written that reason, so read each named sample's `opened.json` and `ended.json` under `accounts/paper1/samples/<registration>/` in the same bucket. Where an entry names no sample, list `accounts/paper1/samples/` there, and take every sample open when paper took the release as owed a replay. `ithildin status --account paper1` shows what the journal says of each strategy's newest sample. Tell the owner what these show, and keep the registration's name off any issue or pull request, since those are public. For a private strategy, keep off them too that any sample is open, as [Keep a private strategy's sample out of public pages](#keep-a-private-strategys-sample-out-of-public-pages) says. Start no replay by hand, because [the overnight replay](architecture/06-runtime.md#what-is-owed-and-what-settles-it) runs each one owed, for an open sample and for one that ended and still owes it. A promotion role without the samples' grant reads the same way, as [Give paper the samples' permissions](#give-paper-the-samples-permissions) says |
| shadow holds a deploy record for the digest | `check-failed` | Shadow's deploy record is missing, or names another digest or no commit | Tell the owner. A digest shadow ran without a record cannot come from the deploy job |
| the digest is attested by sign.yml on main for its commit | `check-failed` | `gh attestation verify` refused the digest | Re-run once. A second failure means the digest was not signed by `sign.yml` on `main` for this commit, so tell the owner and do not pin it by hand |
| the commit's apply to paper, where it has one, passed, waits | none | The push's `tofu apply (paper)` job has not finished | Nothing. A later slot reads it again |
| the commit's apply to paper, where it has one, passed | `check-failed` | The push's `tofu apply (paper)` job failed, was cancelled or was skipped. A line saying GitHub named no single `infra.yml` run for the push means GitHub listed more than one push run for the commit, or one for another commit | Where the job holds a lock, clear it as [Clear a lock a failed apply leaves on paper](#clear-a-lock-a-failed-apply-leaves-on-paper) says, whose last step re-runs it. Otherwise re-run it as that section's step 3 says. A skipped apply follows a failed `fmt` or `validate` job and holds no lock, and "Re-run failed jobs" re-runs that job and the apply after it. Where that job fails again, the cause is in the code, so tell the owner. The next slot promotes once the apply passes. Where no single run was named, tell the owner, because a re-run keeps the same runs |
| paper's VM runs the host files the digest's commit holds, waits | none | Paper's VM was built from a later commit than the digest's, with other host files, so shadow's next digest promotes. Or paper's VM is behind the digest's commit and a newer paper VM job is still running, or GitHub does not list it yet | Nothing. A later slot reads it again. A line naming a job it waits behind, which waits on a protection rule of the `paper-vm` environment, means someone added a reviewer or a wait timer there, so remove it as [Remove the reviewer from `paper-vm`](#remove-the-reviewer-from-paper-vm) says. Nothing pages shadow's pin staying on the digest while paper's VM is ahead, which [#347](https://github.com/l3a0/ithildin-runtime/issues/347) holds |
| paper's VM runs the host files the digest's commit holds | `check-failed` | Paper's VM runs older host files, or an older `.ubuntu-version`, than the digest's commit holds, so it would run the digest on files shadow did not judge it on. The line names the commit paper's VM was built from and the newest paper VM job since, where one waits on a protection rule of `paper-vm` or failed before `Apply`. A line saying a job concluded after its `Apply` step started means paper's VM's host files are unknown. A line saying the passed job ran on a commit not on `main`'s history means a run from a ref other than `main`, such as a tag named `main` carrying an edited `infra.yml`, passed the job, so tell the owner. A line saying no paper VM job has passed means none has on `main` since the job was added | Apply `main`'s head to paper's VM, as [Apply paper's VM from main's head](#apply-papers-vm-from-mains-head) says: dispatch a run from `main`. Where a job failed during its rollout, clear it first, as [Clear a failed VM rollout on paper](#clear-a-failed-vm-rollout-on-paper) says. The next slot promotes once a run of `main`'s head passes its paper VM job |
| neither shadow's bucket nor paper's blocks the digest, and no pause on promotion stands | `blocked` | A rollback blocked the digest | Nothing, unless the block was a mistake. The owner then lifts it with [`ithildin pin unblock`](#ithildin-pin-unblock---environment-e---digest-d) |
| the same step, "a person paused promotion to paper" | `promotion-paused` | A person ran [`ithildin promotion pause`](#ithildin-promotion-pause---reason-why), and the pause stands | Read who set it and why with `aws s3 cp s3://ithildin-runtime-paper/release/promotion-pause.json -` in a tab holding paper's keys. A pause that a recovery, a drill or another procedure on this page set ends by that procedure's own steps. Where paper is stopped and the fix goes forward, take [Bring a fix to a stopped paper account](#bring-a-fix-to-a-stopped-paper-account). Otherwise do nothing until a fix has merged and shadow has run it, and then lift the pause with [`ithildin promotion resume`](#ithildin-promotion-resume), as that command's first rule allows. |
| the promotion record exists | `check-failed` | S3 refused the record, or paper holds one naming another digest, or the one an earlier run created is gone, or it is an earlier run's and does not hold the replay this one owes an open sample | Re-run once. Where the same line comes back and says an earlier run's record needs the owner, give paper the digest with `ithildin pin set`, whose own record names the replay. A record naming another digest, or one that is gone, cannot come from this job, so tell the owner |
| paper's pin names the digest | `check-failed` | The pin write did not succeed, so the pin may name either digest | Re-run, which writes the same digest |
| "the step raised" and a type's name | `check-failed` | A fault in the job's own code | Read the step's code at the run's commit, and tell the owner |
| "the run could not report to the promotion check" | none, so the silence alarm pages once no run reports for 38 hours | CloudWatch refused or failed the report | Read the run's log first. Where an error line before this one says a record in paper's bucket could not be read, take that row's steps, because a re-run finds paper on the release and never says so again. Then re-run once. A second failure means the role's grant on the `Ithildin/Promotion` namespace changed |

#### Give paper its broker key and open its account

Paper trades through Alpaca's paper account, and execution reads the key for it from one `SecureString`, `/ithildin/paper/broker/key`, each time it builds the broker, which [Which modes build a broker](architecture/06-runtime.md#which-modes-build-a-broker) lists. Until the key exists and the account is opened, every paper decision halts. Only the owner runs these steps, once, in this order, after [#574](https://github.com/l3a0/ithildin-runtime/issues/574) has started paper's VM on a release that builds Alpaca's broker. Before then no decision runs on paper, so nothing pages and step 7 has no recover to read. A release from before this one halts each decision under the row "An execution worker that builds no broker" in [Alarms on the order path](halts-and-drills.md#alarms-on-the-order-path) instead. A rotation of the key repeats steps 4 to 7 between sessions, with no order open. A key whose value is not the key's form or is empty, which the page names as `NotTheKeysForm` or `NoValue`, or that Alpaca refuses, which it names as `Unauthorized`, or that is gone once step 6 has written it, which it names as `ParameterNotFound`, is replaced the same way, since nobody holds a copy of it once it is written, but at once, mid-session included, because every build of the broker already halts and no call is in flight to cut. Write the new key before ending the old one at Alpaca, and end the old one only once step 7's recover reads clean under the new one, because while the parameter holds a key Alpaca refuses, every decision halts with `Unauthorized` and a pulled kill switch cancels nothing. [How execution holds the key, and the drill that tries every route to it](architecture/07-deployment.md#how-execution-holds-the-key-and-the-drill-that-tries-every-route-to-it) gives the reasoning.

1. **Apply paper's bootstrap with the grant.** In a checkout of `main`, apply `infra/paper/bootstrap` as [Change a role's grant or the bucket's settings on paper](#change-a-roles-grant-or-the-buckets-settings-on-paper) says. The plan changes one policy, `run-execution` on `ithildin-paper-execution`: it adds `ReadTheBrokerKey`, which allows `ssm:GetParameter` on the key's one ARN, and puts `RefuseTheBrokerKeysOtherReads` and `RefuseEveryParameterButTheBrokerKey` in place of `RefuseTheBrokerKey`. Stop at step 2 of [Check a plan before an apply](#check-a-plan-before-an-apply) on any other change.
2. **Open paper's account** with `uv run --locked --extra ithildin ithildin account open --account paper1 --cash <c>`, where `<c>` is the cash Alpaca's dashboard shows. Expect `paper1 is open with <c> of cash in its journal's entry 1`, and the line that the next recover reads Alpaca's account. From here until step 6, each decision halts and pages under the row "The broker key cannot be read", naming `ParameterNotFound`, which is that alarm firing on paper.
3. **Switch each of paper's strategies off**, so a scheduled decision sends nothing once the key exists. Today paper runs `drill_rest` alone, so run `uv run --locked --extra ithildin ithildin strategy off --account paper1 --strategy drill_rest --reason "before the broker key is written"`. The account is open, so the switch-off is journaled, and the command exits with code 0. An off switch is kept for each strategy by name, so where this step ran before paper ran `drill_rest`, it switched off `chan_bollinger` alone. Then run the command again, from a checkout that lists `drill_rest`, before the release that runs it is promoted to paper, and expect `ithildin status --account paper1` to show `drill_rest` switched off.
4. **Make a paper trading key in Alpaca's dashboard.** Alpaca's paper account holds no money that can leave it. Keep the key id and the secret in the dashboard's window, and copy neither into a file.
5. **Run paper's three drill commands right before the write**, and see the run meet all three conditions of [What the drill after an attach shows](#what-the-drill-after-an-attach-shows), with no hold standing from a change to paper's service control policy or its detach. The commands are those of step 4 of [Attach each account's service control policy](#attach-each-accounts-service-control-policy). This run comes right before every write of the key, a rotation included.
6. **Write the key through standard input**, never as `--value "$key"` on the command line, where the process list shows it. In a tab holding paper's keys, as [Reach the paper account](#reach-the-paper-account) says, run `read -rs key_id`, paste the key id and press Return, then `read -rs secret_key` the same way. Then run the command below, whose `printf` is the shell's own and starts no process.

   ```bash
   printf '{"key_id": "%s", "secret_key": "%s"}' "$key_id" "$secret_key" | aws ssm put-parameter --name /ithildin/paper/broker/key --type SecureString --overwrite --value file:///dev/stdin; unset key_id secret_key
   ```

   Check that it exists with `aws ssm describe-parameters --parameter-filters Key=Name,Values=/ithildin/paper/broker/key`, which prints no value. Never read it back on the laptop. A value that is not that JSON form, with the two names and nothing else, halts each decision under the row "The broker key cannot be read", naming `NotTheKeysForm`.
7. **Read the next decision's recover** with `ithildin status --account paper1`. Recover reads Alpaca's account, so a result with no halt shows that execution can read the key, which the drill's `inside` command leaves out, and that the book and Alpaca's account agree. On the first write that is the opening's cash, no position and no open order. Only a decision that ran after step 6 counts, so a status that shows no run proves nothing about the key. A halt that the book and the broker differ names what differs. Where what differs is the opening's own cash, entry 1 cannot change and `account open` refuses other cash, so stop and raise it on [#513](https://github.com/l3a0/ithildin-runtime/issues/513) before going on. Whether resetting Alpaca's paper account keeps the same account and key is not known. The strategies stay off until the owner switches them on, and paper's first order is [#513](https://github.com/l3a0/ithildin-runtime/issues/513)'s.
8. **End paper's keys**, as [Reach the paper account](#reach-the-paper-account) says.

#### Roll paper back

Two routes roll paper back, the same two [Roll shadow back](#roll-shadow-back) gives, and [What no rollback may go past](#what-no-rollback-may-go-past) holds for both. During a session, take route 2 inside [Roll a release back during a session](#roll-a-release-back-during-a-session): first that section's pull of the kill switch and its wait for the cancel cutoff, then route 2, then its rule on when the `rollback` entry is cleared. No promotion writes paper's pin during a session, so route 1 runs only outside one, and only while no pause on promotion stands. A set switch does not hold its promotion back.

1. **A revert, merged.** Revert the bad pull request. Its merge deploys the revert's digest to shadow, and the promotion job promotes it to paper at its next run outside paper's session hours. Until then paper keeps the bad digest, so take route 2 where that is too slow. Where the fault is an Ubuntu package the build took from the archive, take route 2 and then the `Dockerfile` change that [Roll shadow back](#roll-shadow-back)'s route 1 names.
2. **A pin to a digest paper took, with [`ithildin pin set`](#ithildin-pin-set---environment-e---digest-d---reason-why).**
   1. List the digests paper took with `aws s3 ls s3://ithildin-runtime-paper/release/promotions/`, in a tab holding paper's keys, and pick one that a paper session has run where one did, which `aws s3 ls s3://ithildin-runtime-paper/runs/paper/` and each run's plan show. Paper keeps promotion records, not deploy records, and both the command and the VM refuse a digest with neither.
   2. Read its commit, with `aws s3 cp s3://ithildin-runtime-paper/release/promotions/<earlier>.json -`, and make the checks the command leaves to a person, as [What no rollback may go past](#what-no-rollback-may-go-past) says. Check too that shadow does not block the digest, with `aws s3 ls s3://ithildin-runtime-shadow/release/blocked/<earlier>.json` in a tab holding shadow's keys, which prints nothing where no block stands. The command reads paper's blocks alone, and a digest shadow was rolled back from can carry the fault. Where no digest passes, stop here, move no pin, and go to [Bring a fix to a stopped paper account](#bring-a-fix-to-a-stopped-paper-account).
   3. The owner pauses promotion every time, with [`ithildin promotion pause`](#ithildin-promotion-pause---reason-why), before the pin moves. The block step 4 writes covers the bad digest alone, so without a pause the next merge's digest, which can carry the same fault, reaches paper that night.
   4. Run `ithildin pin set --environment paper --digest <earlier> --reason <why>`. It refuses while a run of the promotion job is unfinished, and names the run. Where it refuses the last digest there is to pick, because that release cannot read what paper holds, go to [Bring a fix to a stopped paper account](#bring-a-fix-to-a-stopped-paper-account). `aws s3 cp s3://ithildin-runtime-paper/release/pin.json -` shows what the pin names at any time.
   5. Record the rollback as a dated line on the issue of the fault, naming both digests and no account, with the words `promotion pause stands`.
   6. The owner lifts the pause with [`ithildin promotion resume`](#ithildin-promotion-resume) once a fix has merged and shadow has run it, as that command's first rule allows, and records that as a second line. The issue stays open until then, so no pause is forgotten. A pause set to keep a sample open ends as case 3 of [When a release changes an order of an open sample](#when-a-release-changes-an-order-of-an-open-sample) says.

This command shows whether a run of the promotion job is in flight. Any status but `completed` means one is.

```bash
gh run list --workflow promote.yml --repo l3a0/ithildin-runtime --limit 5 --json databaseId,status --jq '.[] | "\(.databaseId) \(.status)"'
```

The block covers paper alone, so where shadow runs the bad digest too, roll shadow back as well. Until shadow's pin names another digest, each night's run refuses the bad one under `blocked`, and that alarm stays set. That lasts until shadow's pin moves, unless step 3 of the job holds the bad digest first because a shadow session on it has no matching comparison. So it pages no block of any other digest until ten quiet hours after the last such refusal.

To move the pin forward again to a digest a rollback blocked, the owner first lifts the block with [`ithildin pin unblock`](#ithildin-pin-unblock---environment-e---digest-d), because the VM starts no blocked digest.

Where the earlier digest pins another dead-man schedule or grace, set paper's check back to it before the next session, as [Set the dead-man check's schedule](#set-the-dead-man-checks-schedule) says.

A release from before [#918](https://github.com/l3a0/ithildin-runtime/issues/918) holds no `ithildin-release-replay` program, and paper's VM runs its overnight replay on whatever image the pin names. Pinned back past that merge, every try fails and pages once an hour from 17:45 to 07:45 New York time. So turn the replay off for as long as the pin stays back, by [Turn paper's overnight replay off and on](#turn-papers-overnight-replay-off-and-on). A rollback while a sample is open owes the sample a replay as a new release does, and the first release forward again settles both.

The drill of paper's rollback gates leaving paper, so it stays with the rows on [#11](https://github.com/l3a0/ithildin-runtime/issues/11).

#### Bring a fix to a stopped paper account

Sometimes paper may go back to no earlier digest, as [What no rollback may go past](#what-no-rollback-may-go-past) says, or a halt can end only on a newer release. The fix then goes forward while paper stays stopped. Nothing that stops paper holds a release back, and a pulled kill switch holds the new release as it held the old one.

1. **Keep paper stopped.** Pull paper's switch with `ithildin switch pull --account paper1 --name fix-<issue> --reason "<the fault>; ends once a session's first run used the fix's release"`, under [Every kill switch pull in these steps](#every-kill-switch-pull-in-these-steps). `<issue>` is the number of the fault's issue, or any name no entry uses where it has none yet, so each fault has an entry of its own and a clear for one leaves the others. Pull it whatever else stands, because each other stop may be cleared for its own cause while these steps run. These steps rely on a release that obeys the switch. Where one may send an order while the switch is pulled, take no later step here, and tell the owner at once. [#901](https://github.com/l3a0/ithildin-runtime/issues/901) tracks the steps for such a release.
2. **Have the owner merge the fix, and wait until shadow holds it.** Read shadow's pin with `aws s3 cp s3://ithildin-runtime-shadow/release/pin.json -`, in a tab holding shadow's keys, and then the `commit` in the deploy record of the digest it names, `release/deploys/<digest>.json` in the same bucket. Read both again until that commit is the fix's merge or a later one.
3. **Have the owner lift a pause that stands**, with [`ithildin promotion resume`](#ithildin-promotion-resume), and only once every cause it stands for has ended, as that command's first rule says.
4. **Let the promotion run.** It runs that night, or the owner dispatches it as [Run the promotion job now](#run-the-promotion-job-now) says. Read paper's pin and expect the fix's digest or a later one. Where it names another, leave every stop in place, and read the run as [When the promotion job refuses or waits](#when-the-promotion-job-refuses-or-waits) says.
5. **Wait for a session to run the fix.** Expect `ithildin status --account paper1` to show that digest as the one the session's first run used, and expect no order.
6. **Clear the pull**, only then, by the second rule of [Every kill switch pull in these steps](#every-kill-switch-pull-in-these-steps). A `rollback` entry ends here too, by the same rule, once a session has run a fix for every rollback its reasons name, which `ithildin status` shows. A halt or a hold that needed the fix is cleared by its own steps.

#### Recover from a compromised build

A compromised build step reaches root on every VM whose switch for option 2 is on, the VM's role and every worker's credential, as the first rule of [What shipping the host's files in the image must hold](architecture/07-deployment.md#what-shipping-the-hosts-files-in-the-image-must-hold) says. Root can rewrite the VM's layer, the pin step and its attestation check among them, so a pin back to a clean digest leaves the compromise in place. Only the owner recovers, because the recovery writes credentials. It holds six things before trading resumes.

1. Paper's broker key is deleted at the broker, and every resting order cancelled there.
2. Every account's kill switch is pulled, with `--name compromised`, as [Every kill switch pull in these steps](#every-kill-switch-pull-in-these-steps) says.
3. Every digest the compromised step built is blocked, as [Block a digest by hand](#block-a-digest-by-hand) says, and the merge that built them is reverted, the build step first where it was compromised.
4. Every VM is replaced, the push topic and dead-man addresses are renewed before a new VM reads them at its first boot, and both alarms are shown to work afterwards.
5. No AWS session an old VM could have copied stays valid, and no record written ahead of a session under `runs/<deployment>/` is read as that session's own.
6. Paper's broker key is renewed, the account is checked against the journal with `ithildin status --account paper1` before any switch is cleared, and the recovery is recorded as a dated line on [#691](https://github.com/l3a0/ithildin-runtime/issues/691) before any switch clears, as sub-step 4 of step 9 says.

The nine steps below meet the six, in an order where each step needs the ones before it. Run them in this order, on shadow and paper together. A drill on shadow runs them before shadow's switch for option 2 turns on.

1. [Stop the broker and every account](#stop-the-broker-and-every-account), from a clean checkout.
2. [Revert the compromise](#revert-the-compromise), before any other merge of the recovery.
3. [Block every bad digest and move the pins](#block-every-bad-digest-and-move-the-pins).
4. [Stop every old VM](#stop-every-old-vm).
5. [Revoke every session the compromise could hold](#revoke-every-session-the-compromise-could-hold).
6. [Renew the page addresses](#renew-the-page-addresses).
7. [List what the compromise wrote, and remove what it wrote ahead](#list-what-the-compromise-wrote-and-remove-what-it-wrote-ahead).
8. [Start the new VMs](#start-the-new-vms).
9. [Check the accounts, show the alarms work, and clear](#check-the-accounts-show-the-alarms-work-and-clear).

##### When the compromise's window opens and closes

Steps 3 and 7 read what was built and written in the compromise's window. It opens at the merge of the first pull request that carries the compromise, which `gh pr view <n> --repo l3a0/ithildin-runtime --json mergedAt` prints. It closes at the cutoff step 5's revoke prints, not when the old VMs end, because a session copied from an old VM can write until the revoke. Write both times in UTC with an offset, as `2026-12-18T16:58:16+00:00`, the form `aws s3api` prints a key's `LastModified` in, so the listings below compare like with like. `aws s3 ls` prints the laptop's local time with no offset, so no step reads a time from it.

The compromise is either a step inside the image's build, or a workflow or action that builds and publishes every merge. A compromised workflow also holds the session of every role a workflow on `main` assumes in the window. Step 5 covers both kinds, on shadow, paper and test, whose `ithildin-test-` roles the publish, apply and drift workflows assume.

##### Stop the broker and every account

Every command until step 2's revert lands runs from a checkout of the last commit before the window, never from `main`. A checkout of `main` inside the window, with its dependencies installed from `uv.lock`, can carry the compromise onto the laptop, where the `ithildin` tool runs under the owner's role, the one role every account's policy exempts. That commit must still read the journal's kinds, so [What no rollback may go past](#what-no-rollback-may-go-past) applies to it too, its rule for a journal that lost or changed an entry included. Where one of these rules bars that commit, the owner decides whether to run any command from it.

Code from the window that has already run on the laptop, in any worktree or agent session, may hold every credential the laptop holds: the owner's AWS login and each session it can take, marketlake's root login, and the `gh` token. Where it has run, the recovery runs from a machine that ran none, and treats each of those as compromised. Each is renewed at its source before step 5. Before step 7's listing, no session of any role the owner's login can assume that was taken before the renewal is still valid, and no access key, user, role or trust change made in the window stands. The repository's deploy keys, webhooks, environments, rulesets and secrets are read against what they held before the window. The drill on [#741](https://github.com/l3a0/ithildin-runtime/issues/741) writes the commands for each. Until it does, the owner decides how.

1. **End paper's broker key at Alpaca**, in Alpaca's paper dashboard, so no VM can send an order or a cancel with it. This step is the owner's alone and needs no checkout, so it comes first. Leave `/ithildin/paper/broker/key` as it is, because step 9 overwrites it.
2. **Cancel every resting order at Alpaca's own console.** Paper's VM still runs, so its record of cancels does not count.
3. **Make the clean checkout.** Run `git worktree add ../ithildin-clean <the last commit before the window>`, then `uv sync --locked --extra ithildin` inside it, which installs the dependencies that commit's lock names. Run every `ithildin` command below from it with `uv run --locked --extra ithildin ithildin ...`.
4. **Pull every account's kill switch** as `compromised`, under the rules of [Every kill switch pull in these steps](#every-kill-switch-pull-in-these-steps), with `ithildin switch pull --account <a> --name compromised --reason "build compromised, clears on a pull made from the laptop while a new VM runs, after the recovery"` for each account `ithildin status` lists, today `paper1` and `shadow1`. With paper's key ended, paper's pull names the console and exits with code 4, which sub-step 2 has already done. Leave the entry standing. Step 9 clears it, and only on the line of a pull made from the laptop while a new VM runs.
5. **Pause promotion to paper**, with [`ithildin promotion pause`](#ithildin-promotion-pause---reason-why) and the reason `build compromised, ends once the recovery clears`, so the promotion job takes no digest to paper until the recovery ends. A pulled switch does not hold one back. The pause is a check in the job's own code, so it does not stop a workflow or a copied session the compromise holds, which step 2 ends and step 5 revokes. Where the clean checkout is from before [PR #748](https://github.com/l3a0/ithildin-runtime/pull/748), it has no such command, so write the same record by hand, in a tab holding paper's keys. The job refuses on the record's key alone, and `ithildin promotion resume` lifts it the same way. An answer of `PreconditionFailed` means a pause stands already, which holds the job the same way. Either way, put a dated line with the words `promotion pause stands` on [#691](https://github.com/l3a0/ithildin-runtime/issues/691). The pause stays until these steps lift it, and then only as the first rule of [`ithildin promotion resume`](#ithildin-promotion-resume) allows.

   ```bash
   printf '%s\n' '{"format": 1, "by": "the owner, by hand", "at": "<the time in UTC>", "why": "build compromised, ends once the recovery clears"}' > "$TMPDIR/promotion-pause.json"
   aws s3api put-object --region us-east-1 --bucket ithildin-runtime-paper --key release/promotion-pause.json --body "$TMPDIR/promotion-pause.json" --if-none-match '*'
   ```

On shadow, whose broker is simulated and has no key, sub-steps 1 and 2 do not run, and the pause is paper's alone.

##### Revert the compromise

1. Open a pull request that reverts the merge holding the compromised step, the build step or the workflow first where it was one of them. Revert any later merge of the window that itself adds to the compromise.
2. Merge it before any other merge of the recovery, the capacity merges of steps 4 and 8 included. A compromised workflow or action builds and publishes every merge until its revert, so each recovery merge after the revert builds from clean code, and each one before it would not.
3. From here on, run the `ithildin` tool from a checkout of `main` at the revert or later, with `uv sync --locked --extra ithildin` run again in it.
4. **Stop every workflow run of the window.** A re-run runs its own commit's workflow file, and still assumes the roles that trust `main`, so a session it takes after the revoke is one the revoke does not refuse. Cancel every queued or running run of a merge from the first compromised one up to, but not including, the revert, with `gh run cancel <id> --repo l3a0/ithildin-runtime`, and never re-run one. The revert's own runs and every later one are clean. Before step 7 and again before step 9 clears, confirm that no run of those merges, a re-run or a run still finishing included, could take a session after the cutoff. Any such run means running step 5 again. The drill on [#741](https://github.com/l3a0/ithildin-runtime/issues/741) writes the listing that shows it, and until then the owner decides how. That new cutoff replaces the old one in step 7 and in step 9's record, and a revoke after step 8 halts the new VM, as step 4 says.

##### Block every bad digest and move the pins

1. **List every digest built in the window.** List shadow's deploy records with `aws s3api list-objects-v2 --bucket ithildin-runtime-shadow --prefix release/deploys/ --query "Contents[?LastModified>='<window start>'].[LastModified,Key]" --output text`, and paper's promotion records with the same command on `ithildin-runtime-paper` and `release/promotions/`, each in a tab holding that account's keys. Read each record listed with `aws s3 cp s3://<bucket>/<prefix><digest>.json -`. Every record whose `commit` is a merge of the window, from the first one that carries the compromise up to the revert, names a bad digest. The revert's own digest and every later one are clean.
2. **Block each bad digest on each environment**, as [Block a digest by hand](#block-a-digest-by-hand) says, in `ithildin-runtime-shadow` and in `ithildin-runtime-paper`. A digest paper never took is still blocked there, so a later promotion cannot take it.
3. **Check shadow's pin.** The revert's merge deploys its own digest to shadow, so `aws s3 cp s3://ithildin-runtime-shadow/release/pin.json -` names the revert's digest or a later one. Where it still names a bad digest, because the revert's deploy failed, fix that deploy first, as [When a deploy to shadow fails](#when-a-deploy-to-shadow-fails) says.
4. **Move paper's pin**, by route 2 of [Roll paper back](#roll-paper-back), to a promoted digest built before the window. Check first that the pause on promotion stands, with `aws s3 cp s3://ithildin-runtime-paper/release/promotion-pause.json -` in a tab holding paper's keys, and expect its record. While it stands, the promotion job does not take the revert's digest to paper. `ithildin pin set` refuses a digest that cannot read what paper holds, and [What no rollback may go past](#what-no-rollback-may-go-past) gives the checks it leaves to a person, the confinement floor and a journal that lost or changed an entry among them. Where no promoted digest qualifies, move no pin, and go on with these steps rather than with what route 2 says. Paper's VM then stays at capacity 0 after step 4, and the owner decides when the revert's digest or a later one goes forward. The owner waits until step 7 is done, then takes steps 2 to 4 of [Bring a fix to a stopped paper account](#bring-a-fix-to-a-stopped-paper-account), with the revert as the fix, and step 3 there lifts this recovery's pause. Paper's part of steps 8 and 9 waits until paper's pin names such a digest.

##### Stop every old VM

1. Merge a pull request that sets `vm_capacity` to `0` for shadow's group, in the places [Drill the VM group's rollback](#drill-the-vm-groups-rollback) names, and another for paper's group, in the three places [Start paper's VM after the first promotion](#start-papers-vm-after-the-first-promotion) names. Each is a pull request of its own and changes nothing else. Each may merge during a session.
2. Wait until every old VM has ended. In a tab holding each account's keys, run `aws autoscaling describe-auto-scaling-groups --auto-scaling-group-names ithildin-<e>-vm --query 'AutoScalingGroups[0].[DesiredCapacity,length(Instances)]' --output text`, and go on only once it prints `0` and `0` for both groups.

From here until step 9, expect these pages: the session-ready check at each weekday's open while no VM is in service, the promotion job's refusal under `promotion-paused` or `blocked`, the old dead-man check going down until step 6 deletes it, the drift check's found page on each environment after step 5, and on paper step 8's takeover and every pull failing until step 9 renews the key. Any other page is new trouble.

Step 5 revokes while no VM runs. A revoke after a new VM starts refuses that VM's own sessions until EC2 renews them, which can take hours and pages each hour from the credentials step. Each container's restart switch then reads as `unread`, so execution starts halted and every restart is refused.

##### Revoke every session the compromise could hold

1. **Revoke as the owner's role.** On shadow and on paper, the account's policies refuse an IAM write on the VM's, execution's, monitoring's and the supervisor's roles to every principal but `OrganizationAccountAccessRole`, so run these in a tab holding that account's keys, which is that role. Run the same on test, whose roles the workflows assume.
2. **Revoke every role a VM session or a workflow on `main` could hold**: the VM's role, each process role, and the image, deploy, apply, promotion, VM change and drift roles, and on test the apply, CI and drift roles. A copied VM session could have taken a process role's session before the revoke, and a compromised workflow holds the workflow roles. The list below leaves out the roles that EventBridge and the scheduler assume, whose names end in `-route` or `-due`, which no VM or workflow holds. The policy is the one the IAM console's ["Revoke active sessions"](https://docs.aws.amazon.com/IAM/latest/UserGuide/id_roles_use_revoke-sessions.html) adds, which refuses every session issued before its time. The cutoff sits ten minutes ahead, because a copied VM session can take a new process role session until the VM's own policy lands, and that session would be issued after a cutoff of now. The loop prints the cutoff, which closes the window, and the roles it revoked. Check them against the list above, and wait until the cutoff has passed before step 7.

   ```bash
   cutoff="$(date -u -v+10M +%Y-%m-%dT%H:%M:%SZ 2>/dev/null || date -u -d '+10 min' +%Y-%m-%dT%H:%M:%SZ)"
   if [ -z "$cutoff" ]; then echo "no cutoff: nothing revoked"; else
   echo "cutoff $cutoff"
   for role in $(aws iam list-roles --query 'Roles[].RoleName' --output text | tr '\t' '\n' | grep '^ithildin-<e>-' | grep -vE -- '-(route|due)$'); do
     aws iam put-role-policy --role-name "$role" --policy-name AWSRevokeOlderSessions --policy-document "{\"Version\":\"2012-10-17\",\"Statement\":[{\"Effect\":\"Deny\",\"Action\":[\"*\"],\"Resource\":[\"*\"],\"Condition\":{\"DateLessThan\":{\"aws:TokenIssueTime\":\"$cutoff\"}}}]}" && echo "revoked $role" || echo "FAILED $role"
   done
   fi
   ```

3. **Where the compromise was a workflow or action, read the drift report** after the revert, as [When the drift check finds a difference](#when-the-drift-check-finds-a-difference) says, for any change made outside an apply.
4. **Leave the revoke's policy in place for a day.** `aws_iam_role_policies_exclusive` in `infra/modules/bootstrap/roles.tf` removes `AWSRevokeOlderSessions` at the next bootstrap apply, which lets every session issued before the revoke act again. So run no bootstrap apply on any of the three accounts until the longest session issued before the revoke has expired. Test's bootstrap counts, because its drift module removes the policy from `ithildin-test-drift` the same way. A session of every role but the VM's and the image build's lasts at most 3,600 seconds. Those two roles reach their instances as instance credentials, which can last longer, so the drill measures how long the VM's last, and the wait is a day or that measured lifetime, whichever is longer.
5. **Read every drift run's report until that apply.** Each run reports the revoke's policy on each role as a difference, which is expected. The found alarm stays set while each run reports it, and while it is set a second difference sends no new page, as [When the drift check finds a difference](#when-the-drift-check-finds-a-difference) says. So a change a copied session made would page nobody. Read each run's report in `/ithildin/<e>/drift` for any line other than the revoke's policy, and handle each such line by that section.

##### Renew the page addresses

A VM reads the push topic and the dead-man address once, at its first boot, because `ithildin-settings.service` is a oneshot unit wanted by `multi-user.target`. The VM's role may read both parameters, so a copied VM session still valid would read new ones. So this step comes after the revoke and before step 8, while no VM runs. Take it on each environment, in a tab holding that account's keys, with `<e>` its name.

1. **Make a new ntfy topic** under a name nobody can guess. Subscribe the owner's phone to it. Unsubscribe the phone from the old topic only after sub-step 5 shows every alarm reaching the new one, because root on an old VM knows the old topic and could post false pages to it.
2. **Write the new topic** through standard input, never on the command line, where the process list shows it, as [Give paper its broker key and open its account](#give-paper-its-broker-key-and-open-its-account) writes the key. Run `read -rs address`, then `printf '%s' "$address" | aws ssm put-parameter --name /ithildin/<e>/heartbeat/push_topic --type SecureString --overwrite --value file:///dev/stdin`.
3. **Move the session-ready route's destination**, which the drift check's and the promotion job's pages use too, with `printf '%s' "$address" | aws events update-api-destination --region us-east-1 --name ithildin-<e>-push --invocation-endpoint file:///dev/stdin`, then `unset address`.
4. **Replace the dead-man check.** A check takes a new ping address only as a new check, and root on an old VM could keep pinging the old one.
   1. Read the old check's name, schedule, grace and description on healthchecks.io, and note which checks each integration reaches, as shadow's setup does in [Set it up, before the merge that adds it](#set-it-up-before-the-merge-that-adds-it-1).
   2. Delete the old check.
   3. Create the new check with the old one's name, schedule, grace and description.
   4. Add an ntfy integration that posts to the new topic. Give it to the new check alone, turn it off on every other check, marketlake's included, and give the new check email and this integration only. Delete the old ntfy integration, which posts to the old topic. Read the result back on the Integrations page, as shadow's setup does.
   5. Write the new check's own ping address, `https://hc-ping.com/<uuid>`, with `read -rs address`, then `printf '%s' "$address" | aws ssm put-parameter --name /ithildin/<e>/heartbeat/dead_man --type SecureString --overwrite --value file:///dev/stdin`, then `unset address`.
   6. Send the check a failure through the parameter, as sub-step 8 of step 5 of shadow's setup does, and expect `OK HTTP 200`, the check down, and the page on the new topic and in the inbox and on no other topic. No VM pings the check yet, so a failure is safe now, and a failure to a running check would leave it down and silent.
   7. Pause the check, with its manual resume left off, so the new VM's first ping resumes it.
5. **Show the new address works**, by steps 1 to 4 of [Drill the push topic](#drill-the-push-topic), with `<e>`'s names, which need no VM. Expect each push on the new topic and on no other, the old one included, then unsubscribe the phone from the old topic.

##### List what the compromise wrote, and remove what it wrote ahead

The process roles may create journal entries, as execution, monitoring and the supervisor do, halts, pages, leases, a run's records and, on shadow, the calls under `sim/<account>/` that make the simulated broker's book. Root on an old VM, or a copied session, may have written any of these in the window. Run every command below in a tab holding that account's keys, which is the owner's role, the only one the delete under `runs/` admits.

1. **List every object created in the window**, in each environment's bucket. This covers every prefix a process role's grant in `infra/modules/bootstrap/roles.tf` lets it create, among them `journal/`, `runs/`, `sim/`, `accounts/<account>/`, `heartbeats/`, `flags/`, `load/` and `leases/`. The listing has no upper bound, because no VM runs and every session is revoked by now, so it costs only a few clean objects more and no clock can drop one. It lists current objects only. A record that a session of the owner's role hid under `runs/` in the window shows only as a delete marker, so list those too, with `aws s3api list-object-versions --bucket ithildin-runtime-<e> --prefix runs/ --query "DeleteMarkers[?LastModified>='<window start>'].[LastModified,Key,VersionId]" --output text`. Keep both listings outside the repository.

   ```bash
   aws s3api list-objects-v2 --bucket ithildin-runtime-<e> --query "Contents[?LastModified>='<window start>'].[LastModified,Key]" --output text > <file outside the repository>
   ```

2. **Remove each record written ahead.** A run's key is its session date, `runs/<deployment>/<YYYY-MM-DD>/`, so a record written for a later session waits there for that session, and no later write replaces it. Every object in the listing under a run whose date is a session that had not started by the cutoff is such a record. Never delete a key under a run whose session had started, because a hidden halt or send result there lifts what it held for the rest of that session. The run open at the cutoff keeps whatever the compromise wrote in it, and step 9 clears only in a later session, so no record of that run is read with a switch clear. Where a record removed is a drill's plant the owner wrote, under `drills/` of a run, plant it again. Remove each with a plain delete, under the owner's exception to the bucket's refusal, which [Rule 1: what the bucket's policy refuses](design.md#rule-1-what-the-buckets-policy-refuses) states. Never pass `--version-id`, which the bucket refuses to everyone. The delete needs this change's bucket policy applied on that environment. Where the delete is refused, or `head-object` still finds the key, the record stands, `compromised` stays pulled, and the owner decides.

   ```bash
   aws s3api delete-object --bucket ithildin-runtime-<e> --key <key>
   aws s3api head-object --bucket ithildin-runtime-<e> --key <key>
   aws s3api list-object-versions --bucket ithildin-runtime-<e> --prefix <key> --query '[Versions[].VersionId,DeleteMarkers[].VersionId]'
   ```

   Expect the `head-object` to answer `Not Found`, and the listing of versions to show the record's version kept beside a delete marker. The policy's refusal of every version delete keeps that version as evidence, and the session's own create-only write later lands on the key and reads as the record. Note each removed key's run, the hidden version's id and the delete marker's id for step 9's record. The run and the version's id find the version with one `list-object-versions` over the run, so the record names no key, which can hold an order id.

   Each delete marker in the second listing that sub-step 2 did not make may hide a record the window removed. Name each in step 9's record with its run, the marker's id and the hidden version's id, keep `compromised` pulled, and the owner decides. The drill on [#741](https://github.com/l3a0/ithildin-runtime/issues/741) writes how such a record is put back.
3. **Resolve every journal entry and broker call in the listing** against the broker's own record before step 9 checks the account. On paper that record is Alpaca's order and fill history. Where the broker differs from the book, correct the book with [`ithildin override`](#ithildin-override---account-a). On shadow no outside record exists, so the listing itself is the check, and every entry and call in it must be one shadow's own runs wrote.
4. **Undo each forged entry of a kind only a person writes.** `PERSON_KINDS` in `journal/entries.py` lists those kinds, such as `clear` and `strategy_on`, and `outside_fill` is one more. The S3 grant cannot tell an entry the compromise wrote from the owner's, so any entry of those kinds in the window that the owner did not write is forged. Undo its effect before any switch clears, such as switching a strategy off again with `ithildin strategy off` after a forged `strategy_on`.
5. **Where an entry or a call cannot be corrected, retire the account.** A forged journal entry that sits ahead of the journal's last real entry, or a forged call under `sim/`, cannot be removed, because the bucket refuses every delete under `journal/` and `sim/`, and `ithildin override` cannot correct it. Where one is found, the owner decides whether to retire the account and open a new one with [`ithildin account open`](#ithildin-account-open---account-a---cash-c), which needs its own row in `ACCOUNTS` and its grants, as that command's case 5 says.

##### Start the new VMs

1. Merge the revert of each capacity pull request of step 4, each a pull request of its own. Read paper's pin just before paper's merge, because a copied session could have written it until step 5's revoke, and the pause keeps the promotion job from moving it. Where it names another digest than step 3 left there, do not merge, and take step 3 again. Shadow's pin moves with each merge to `main`, so this read cannot tell the same of shadow's. Where step 3 found no digest to pick, paper's merge waits as step 3's fourth sub-step says, and this read is not needed.
2. Expect each merge's rollout to wait for a new VM in service and pass, and the read of step 4 to print `1` and `1`. Each new VM reads the new addresses at its first boot.
3. Since [PR #791](https://github.com/l3a0/ithildin-runtime/pull/791), a new VM's execution takes over a send stage an old VM left, reading the claim and stage records that VM wrote. On paper, with its key ended, the takeover and every pull fail and page until step 9 renews the key. Expect those pages.

##### Check the accounts, show the alarms work, and clear

1. **Renew paper's broker key**, by steps 4 to 7 of [Give paper its broker key and open its account](#give-paper-its-broker-key-and-open-its-account), between sessions, with no order open. Step 7's recover, read with `ithildin status --account paper1`, checks the account against Alpaca. On shadow there is no key, so read `ithildin status --account shadow1` for the next decision's recover.
2. **Check the dead-man check** after the new VM's first session, as [Check the dead-man check after shadow's first session](#check-the-dead-man-check-after-shadows-first-session) says, with that environment's check, and expect it to read up.
3. **Drill the push topic** on each environment, by the five steps of [Drill the push topic](#drill-the-push-topic), with paper's names on paper, and expect each push on that environment's new topic and on no other, the old one included. On paper, record it as [Record a drill](#record-a-drill) says, and open no registered sample before that. The record from before the new address still reads as passing, and `ithildin sample open` cannot see that the address changed.
4. **Record the recovery** as a dated line on [#691](https://github.com/l3a0/ithildin-runtime/issues/691), naming each digest blocked, the merges that built them, the revert, each credential renewed, each record removed and each record the window hid, with its run, hidden version id and delete marker id, the window's start and the cutoff, and whether the pause on promotion still stands, and no key, account, order id or credential value. It goes on before the clear, so trading resumes only once it stands.
5. **Clear `compromised`**, by the rules of [Every kill switch pull in these steps](#every-kill-switch-pull-in-these-steps). A `switch_done` entry written in the window may be forged, so it does not count. Pull again under `compromised` from the laptop while the new VM runs, in an open session before the cancel cutoff, after paper's key is renewed, and clear only on the line of that pull, once the send of each decision already due has ended. That pull falls in a session that started after the latest cutoff and after the last run of step 7, which sub-step 2's wait for the new VM's first session gives unless step 2 revoked again after that session. Do this only once sub-steps 1 to 4, step 7's listing and step 2's list of runs are resolved.
6. **Lift the pause on promotion**, where it still stands, with [`ithildin promotion resume`](#ithildin-promotion-resume), once shadow has run a session on the revert's digest or a later one, and only as that command's first rule allows. The next run then brings paper forward. Record it as a second dated line on [#691](https://github.com/l3a0/ithildin-runtime/issues/691).
7. **Apply each bootstrap from `main`** once step 5's wait has passed and the drift reports since the revoke hold no line but the revoke's policy, as [Change a role's grant or the bucket's settings](#change-a-roles-grant-or-the-buckets-settings) says for shadow and [Change a role's grant or the bucket's settings on paper](#change-a-roles-grant-or-the-buckets-settings-on-paper) for paper. Expect the plan to remove `AWSRevokeOlderSessions` from each revoked role and to change nothing else. The next drift run then reads `pass:`. Test's bootstrap removes it from `ithildin-test-drift`. On test's apply and CI roles, which no bootstrap manages that way, remove the policy from each role the loop revoked there with `aws iam delete-role-policy --role-name <role> --policy-name AWSRevokeOlderSessions`.

### Check an apply on shadow and paper

A check in `infra/ci/`, on the protected stores, stands between a plan and its apply on shadow and on paper, beside the check on routes that [Infrastructure code: when a change that can stop a cancel applies](design.md#infrastructure-code-when-a-change-that-can-stop-a-cancel-applies) names. Each of the three apply jobs, `tofu apply (shadow)`, `tofu apply (paper)` and `tofu apply (paper VM)`, runs it after its plan, and the owner's own apply from the laptop runs it the same way. A job that fails at a check has applied nothing. Each check refuses anything it cannot read or work out, and a refusal always exits with a status other than 0.

#### Check a plan before an apply

`infra/ci/refuse_store_changes.py` protects each environment's runtime bucket, which holds the journal, the halt state, the lease and the owner's records, none of which can be captured again. It refuses a plan that deletes, replaces, creates or updates that bucket. It also refuses one that creates, updates or deletes any other S3 resource naming it, such as a lifecycle rule, the bucket policy, an object, or a replication, log or inventory that writes into it. It finds the bucket by its name, its ARN or its domain name anywhere in a change, so it refuses the change whether or not the bucket's block is still in the code. A plan that holds a bucket's own `aws_s3_bucket` with Object Lock on, before or after, makes that bucket protected too, so a store's own configuration keeps it protected even where a revert has dropped its name from the check's list. A value the plan does not know yet counts as a protected bucket below a key naming a bucket or a destination, at any depth, in a Cloud Control resource's desired state, or where the plan knows nothing of the change, except a bucket's own outputs, an object's `bucket_key_enabled`, and the account that owns a bucket. What passes with no override:

1. A `no-op` and a `read`, which change nothing.
2. A `forget` of the bucket itself, which a `removed` block with `destroy = false` plans. A forget takes a resource out of OpenTofu's state and leaves it acting in AWS, so the bucket and its data stay where they are.
3. A `forget` of a resource attached to the bucket, only where the same plan forgets that bucket too, as a rollback that detaches a whole store does. A forget of one setting on its own is refused, logged as `forget without its bucket`, because the setting would go on acting on a bucket that stays under the code, with nothing in the state to change it and the drift check reading `pass:`.
4. An import of the bucket or of a resource attached to it, only where it changes nothing, its id is a protected bucket's name, and the resource names that bucket, which is how a roll forward brings a detached store back, as [Roll a change to a protected store back and forward](#roll-a-change-to-a-protected-store-back-and-forward) says.

A change naming the bucket that lists no actions is a plan the check cannot read, so it is refused, logged as `no actions`. Its log names each refused change's address and actions, an import's starting with `import`, and no value. Lines no override passes come first, as the paragraph below says.

No apply job's configuration holds a bucket, so a job that fails at `Refuse a plan that changes a protected store` means a change brought a bucket into a configuration the workflow applies. Revert that change. The workflow takes no override for this check.

A bootstrap or a bucket is applied by hand, from the laptop. There, save the plan, check it, and apply the saved plan, in place of a bare `apply`. The check runs under the repository's own Python through `uv`, because the laptop's `python3` may be older than it needs.

1. Run the `init` that [Set it up, before the merge that adds it](#set-it-up-before-the-merge-that-adds-it-1) under shadow's setup names, or [Set paper up, before the merge that adds its apply job](#set-paper-up-before-the-merge-that-adds-its-apply-job) for paper, then `tofu -chdir=<root> plan -out=check.tfplan` with the same `-var` values its `apply` takes. Here `<root>` is the configuration, such as `infra/shadow/bootstrap` or `infra/paper/bucket`. For shadow's bootstrap, put `ls infra/shadow/bootstrap/moved.tf &&` in front of the plan, as shadow's setup does, because a checkout without that file plans destroying every role.
2. **Read the plan step 1 printed** against what the section that sent you here expects. `tofu apply check.tfplan` asks no question before it acts, so this read takes the place of answering no. The apply may run at any time, during a session too, so also look for a change that removes or narrows anything execution needs to cancel an order, as [Infrastructure code: when a change that can stop a cancel applies](design.md#infrastructure-code-when-a-change-that-can-stop-a-cancel-applies) lists. Where that section says to answer no, or the plan holds either kind of change that the merged pull request does not mean, stop here with nothing applied, and run `rm <root>/check.tfplan`.
3. Run `tofu -chdir=<root> show -json check.tfplan | uv run --frozen python infra/ci/refuse_store_changes.py && echo PASSED`.
4. Only where step 3 ended with `PASSED`, run the check again and the apply as one command, `tofu -chdir=<root> show -json check.tfplan | uv run --frozen python infra/ci/refuse_store_changes.py && tofu -chdir=<root> apply check.tfplan`, adding to the check whatever step 3 needed. Then, whether or not the apply ran, run `rm <root>/check.tfplan`, because a saved plan holds the configuration's values. Where execution pages, a kill switch's pull goes unserved or the dead-man check pages after an apply made during a session, do what [Roll back a bad apply on paper](#roll-back-a-bad-apply-on-paper) says, from its first step. On shadow only the revert applies, as [Roll back a bad apply on shadow](#roll-back-a-bad-apply-on-shadow) says.
5. Where step 4's apply ran with `--override`, record it as a dated line on the issue of the pull request that merged the change. The line names the configuration, the check overridden and the reason, and no account or figure. It also gives the commit of `main` applied, each refused line the override passed, and for a line the check named, the owner's words. The laptop's warnings reach only the terminal.

Two kinds of refused change are never overridden. The store check refuses them even with `--override`. Whether or not an override is given, it says that no override passes them, and prints those lines first. It then prints the rest under a line of their own. Read the rest too, because it can be their cause, such as the bucket's own `delete` where a rollback's `removed` block misses it. Stop with nothing applied, run `rm <root>/check.tfplan`, and fix the lines no override passes in a pull request.

1. **A `delete` or a replace of one of six settings.** Either takes the setting out of the code's reach rather than restoring an earlier value, and a replace whose create names another bucket leaves the store without it.
   - Versioning, `aws_s3_bucket_versioning`. S3 refuses to suspend versioning while Object Lock is on, so the delete fails, or leaves versioning on with nothing in the code to keep it so.
   - Object Lock, `aws_s3_bucket_object_lock_configuration`. Object Lock cannot be turned off once it is on, so the delete leaves it acting outside the code.
   - The public access block, `aws_s3_bucket_public_access_block`, and the ownership controls, `aws_s3_bucket_ownership_controls`. Deleting either opens the bucket to grants that let others read it.
   - The EventBridge notification, `aws_s3_bucket_notification`. Every route's rule in `infra/modules/routes/main.tf` hears S3's own `Object Created` or `Object Deleted` event on the bucket, which reaches EventBridge only through the notification, so deleting it stops a kill switch's event reaching execution.
   - The policy, `aws_s3_bucket_policy`. Deleting it drops the rules that refuse deletes.
2. **A forget logged as `forget without its bucket`.** Detach a whole store as [Roll a change to a protected store back and forward](#roll-a-change-to-a-protected-store-back-and-forward) says, or change the setting by a forward change.

Change one of those six settings by a forward change that plans an `update`.

An apply of a bucket configuration that changes the bucket's settings is refused by step 3 on purpose, because it changes a protected store. Where the change is the one the merged pull request means, check that each refused line names an address that pull request changes, and read each change in `tofu -chdir=<root> show check.tfplan`. The check compares each refused change with what AWS held when step 1's plan read it, and lists under `Removes or narrows a protection, or the check cannot show it does not` each change that removes or narrows a protection of the store's data or its events, every change to the bucket's policy, and each change it cannot compare, with what it found. An override passes a plan with no line under that heading, whatever the code, a pull request or another step says. A line there passes only on the owner's yes in chat, and only in one of three cases.

1. The change removes or narrows no protection of the store's data or its events compared with what AWS holds now.
2. The change is a read grant to one of the platform's own roles.
3. The change is a narrowing the owner has ruled, where all three of these hold.
   1. An entry of design.md's [Decisions](design.md#decisions) records the owner's own ruling of the narrowing, with a link to it, as entry 3 of 2026-12-18 does for the owner's plain delete under `runs/`.
   2. Every statement the named line lists is one that entry names, changed as it says.
   3. The line names no other change, such as one outside the statements or one the check cannot place.

Ask naming the line and what it changes, for a read grant the role and the statement, and for a narrowing the owner ruled the Decisions entry. For a create, first read what AWS holds, as [Read a store's settings by hand](#read-a-stores-settings-by-hand) says, because the plan shows none of it. Fix any other line in a pull request, and never override it. [#820](https://github.com/l3a0/ithildin-runtime/issues/820) tracks how to judge each kind of named line. Then add `--override "<reason>"` to the store check in steps 3 and 4, naming the pull request, on one printable line with no `::` or `%`. It prints the refused changes beside the reason and exits 0.

#### Roll a change to a protected store back and forward

A protected store holds data that cannot be captured again, so a rollback of the change that created it takes it out of OpenTofu's state and leaves it, and its data, where it is. A roll forward brings it back by the bucket's name. [Infrastructure code: rolling a change back and forward](design.md#infrastructure-code-rolling-a-change-back-and-forward) gives the reasoning. A protected store lives in a bucket configuration, `infra/<e>/bucket` or `infra/modules/bucket`, which the owner applies from the laptop. So no workflow applies either step.

These steps are for a change that created a store. They never detach a setting a change added to a store that already existed, such as a lifecycle rule or the policy, because a forget leaves the setting acting on the store in AWS while the drift check reads `pass:`. The store check refuses such a forget. Undo such a change by a forward change that plans an `update` back to the setting's earlier value, which the store check refuses until the owner overrides it, as [Check a plan before an apply](#check-a-plan-before-an-apply) says. Where the setting did not exist before the change, removing it plans a `delete`. An override passes that `delete` for the lifecycle rules, and for the encryption only on the owner's yes in chat, because the store check names it. For the other six settings no override passes it, and the setting stays, changed by an `update`.

Between a merge and its apply from the laptop, the drift check finds the merged change not yet applied and pages once, as for any bucket configuration, so apply soon after the merge. The found alarm stays set up to seven hours after the last run that found the difference, and while it is set another difference sends no new page, as [When the drift check finds a difference](#when-the-drift-check-finds-a-difference) says, so read the drift report until it reads `pass:`.

To roll back:

1. In a pull request, revert the change. For each resource it brought under the code that names a protected bucket, the bucket and each resource attached to it, add a `removed` block naming its address with `lifecycle { destroy = false }`. Where the change added a whole module, one block naming the module, as `from = module.bucket`, covers every resource in it. Remove any output that names the module too. Keep the store's bucket name in the store check's list, `PROTECTED` in `infra/ci/refuse_store_changes.py`, even where the revert takes its account out of the account table, `core.ACCOUNTS`, because a plan for a configuration that does not hold the bucket finds the store by that name alone. A plan for the store's own configuration also finds it by its Object Lock, which AWS never lets be turned off, so there the check refuses a delete that a missing `removed` block plans even where a revert has dropped the name. The name leaves the list only in a change that retires the store, never while it is detached. A forget changes nothing in AWS, so a setting that is itself the fault, such as a lifecycle rule that could expire objects, is undone before the store is detached, never after, as [Undo a faulty setting before a rollback detaches its store](#undo-a-faulty-setting-before-a-rollback-detaches-its-store) says. Do that before this step.
2. Once it merges, apply the configuration from `main` as [Check a plan before an apply](#check-a-plan-before-an-apply) says. Expect each of those addresses planned as a forget, and nothing destroyed, created or changed. The store check passes with no override. A delete of any of them means a `removed` block is missing, and the store check refuses it.
3. Run the drift check with `gh workflow run drift.yml --repo l3a0/ithildin-runtime`, and expect `pass:` for the environment.

While the store is detached, the drift check compares nothing of its settings, so a change made to them by hand goes unseen until the roll forward, which refuses an import that would change them. Roll forward soon.

To roll forward:

1. In a pull request, restore the change's code and delete the `removed` blocks. For each address step 1 detached, add an `import` block naming it, with `id` set to the bucket's name, which the restored code already holds. The bucket and each resource `infra/modules/bucket` attaches to it import by that name.
2. Once it merges, apply the configuration from `main` as [Check a plan before an apply](#check-a-plan-before-an-apply) says. Expect each address planned as an import with no change, and the plan's last line to add, change and destroy nothing. The store check passes with no override. A line it refuses that starts `import` means the import's id is not the bucket's name, or the code no longer matches what AWS holds, such as a lifecycle rule that differs. Stop there with nothing applied, because applying it would change the store. Fix the code in a pull request, or give the `--override` that section describes, only as its rule for a line under the check's heading allows.
3. Run the drift check again, and expect `pass:`.

The `import` blocks may stay. Once the import is applied, a plan that still holds them shows each address as `no-op`, with nothing imported again.

##### Read a store's settings by hand

The store check cannot tell a faulty setting from a sound one, and while a store or a setting is detached the drift check reads `pass:` and compares nothing of it. So the reads below check each setting from AWS by hand, with `<e>` as `shadow` or `paper`.

**Table:** The read for each setting `infra/modules/bucket` attaches to a store, and what each read should print

| Setting | Resource | Read | Expected read |
| --- | --- | --- | --- |
| Versioning | `aws_s3_bucket_versioning` | `aws s3api get-bucket-versioning --profile ithildin-<e> --region us-east-1 --bucket ithildin-runtime-<e>` | `"Status": "Enabled"` |
| Object Lock | `aws_s3_bucket_object_lock_configuration` | `aws s3api get-object-lock-configuration --profile ithildin-<e> --region us-east-1 --bucket ithildin-runtime-<e>` | `"ObjectLockEnabled": "Enabled"` and no `Rule` |
| Encryption | `aws_s3_bucket_server_side_encryption_configuration` | `aws s3api get-bucket-encryption --profile ithildin-<e> --region us-east-1 --bucket ithildin-runtime-<e>` | `"SSEAlgorithm": "AES256"` |
| Public access block | `aws_s3_bucket_public_access_block` | `aws s3api get-public-access-block --profile ithildin-<e> --region us-east-1 --bucket ithildin-runtime-<e>` | each of the four fields `true` |
| Ownership controls | `aws_s3_bucket_ownership_controls` | `aws s3api get-bucket-ownership-controls --profile ithildin-<e> --region us-east-1 --bucket ithildin-runtime-<e>` | `"ObjectOwnership": "BucketOwnerEnforced"` |
| EventBridge notification | `aws_s3_bucket_notification` | `aws s3api get-bucket-notification-configuration --profile ithildin-<e> --region us-east-1 --bucket ithildin-runtime-<e>` | `"EventBridgeConfiguration": {}` |
| Lifecycle rules | `aws_s3_bucket_lifecycle_configuration` | `aws s3api get-bucket-lifecycle-configuration --profile ithildin-<e> --region us-east-1 --bucket ithildin-runtime-<e>` | the rules the configuration passes the module as `lifecycle_rules`, which shows only that the code is in force, not that the rules are sound. [#817](https://github.com/l3a0/ithildin-runtime/issues/817) tracks how to tell a sound one. |
| Policy | `aws_s3_bucket_policy` | `aws s3api get-bucket-policy --profile ithildin-<e> --region us-east-1 --bucket ithildin-runtime-<e>` | the statements the module builds as `local.statements`, which shows only that the code is in force, not that the policy is sound. [#817](https://github.com/l3a0/ithildin-runtime/issues/817) tracks how to tell a sound one. |

A read that prints anything else shows a setting that is faulty or missing, and a missing setting does not always show as an error.

- A notification with no configuration prints nothing.
- Encryption always prints S3's default. Object Lock and versioning always print `Enabled` on these buckets, which turn Object Lock on at creation, and S3 refuses to suspend versioning while it is on. None of these three reads can show that the module's resource is gone, so only the plan in `tofu show` shows it.
- The public access block, the ownership controls, the lifecycle rules and the policy fail with an error naming the missing configuration, such as `NoSuchLifecycleConfiguration` or `NoSuchBucketPolicy`.

##### Undo a faulty setting before a rollback detaches its store

A rollback's `removed` blocks forget every setting of the store, a faulty one included, and the store check passes them with no override. Once a setting is forgotten no `update` can reach it, and it goes on acting on the store while the drift check reads `pass:`. So before the rollback's step 1, read each setting the change brought, as [Read a store's settings by hand](#read-a-stores-settings-by-hand) says, and undo any faulty one by a forward change applied as [Check a plan before an apply](#check-a-plan-before-an-apply) says. Start the rollback only once a read shows the undo took. [#817](https://github.com/l3a0/ithildin-runtime/issues/817) tracks the written steps for that undo.

##### Bring back a setting a forget already detached

A setting already forgotten acts on the store with nothing reading it. A rollback may have detached it with its store, or an older apply may have forgotten it alone, before the store check refused that. It comes back under the code by an `import` block.

1. Read the setting, as [Read a store's settings by hand](#read-a-stores-settings-by-hand) says, and compare it with the value the code holds.
2. In a pull request, bring the setting back under the code.
   - Where a rollback detached the whole store, roll forward as the "To roll forward" steps of [Roll a change to a protected store back and forward](#roll-a-change-to-a-protected-store-back-and-forward) say.
   - Where the setting was forgotten alone, restore its block, delete its `removed` block, and add one `import` block naming its address, with `id` set to the bucket's name.
3. Once it merges, apply the configuration from `main` as [Check a plan before an apply](#check-a-plan-before-an-apply) says.
   - Where step 1's read matched, expect the import to plan no change. The store check passes it.
   - Where it differed, expect an import with an `update`, which the store check refuses with a line starting `import/update`. Check in `tofu -chdir=<root> show check.tfplan` that the update sets the value the code holds. Then give the `--override` that section describes, only as its rule for a line under the check's heading allows, and record it.
   - Where any line plans a `delete`, or anything other than those imports, stop with nothing applied, and run `rm <root>/check.tfplan`.
4. Where the import fails because AWS holds none of the setting, a new pull request removes that address's `import` block, so the plan creates the setting. The store check refuses the create and names it, because it cannot show what AWS held, so it passes only on the owner's yes in chat, as that section says. Apply it from `main` once it merges.
5. Read the setting again, and expect the value the code holds. Where it differs, stop, and fix the code in a pull request. Then run the drift check, and expect `pass:`.

##### When GitHub does not answer

Trading never waits for GitHub here, because sessions run on the VM and a bucket configuration is applied from the laptop. A rollback can go ahead without GitHub, and a roll forward waits for it.

1. Commit the rollback's step 1 on a local branch from the last fetched `main`. The laptop's checkout of that configuration needs its providers already installed by an earlier `init`, because OpenTofu downloads them from GitHub.
2. Apply it from the laptop as the rollback's step 2 says, with the same check. A branch from an older `main` can plan to undo a later change, so stop at any line other than a forget.
3. Record it as a dated line on the issue of the change rolled back, once GitHub answers, naming the configuration and the local branch, and that the drift report lists the store's addresses as a `create` until the merge. That report is otherwise the one a lost store would give, and its page stays set for hours after the merge.
4. Open the pull request from that branch, and merge it.

The drift check runs on GitHub, so while GitHub does not answer it sends no result, and its alarm for a missing result pages once the bound in `infra/drift.json` passes. That page is expected. The alarm returns to `OK` once GitHub runs the check again, which sends no page of its own.

Until it merges, `main` still holds the change, so the drift check pages for it. A later apply from `main` before that merge plans the store as a create, which the store check refuses. Never override that refusal, because the create would put the settings `main` holds back over the store. A roll forward made the same way would leave `main` holding the `removed` blocks, and an apply from `main` would then detach the store again with nothing refusing it, so a roll forward is only ever applied from `main`.

#### Drill rolling a protected store back and forward

This drill runs the steps above on paper, on paper's own bucket configuration, because it is the one protected store paper holds and the drift check already reads its settings. Run it in a tab holding paper's keys, and record it on [#757](https://github.com/l3a0/ithildin-runtime/issues/757).

1. Read the version of an object the bucket holds, the plan of paper's last session, with `aws s3api head-object --bucket ithildin-runtime-paper --key runs/<deployment>/<YYYY-MM-DD>/plan.json --query VersionId --output text`, and keep it in the terminal.
2. Run the drift check, and expect `pass:` for paper.
3. Roll back as the steps above say. The pull request removes the `module "bucket"` block and the `bucket` output from `infra/paper/bucket/main.tf`, with the tests that read them, and adds `removed { from = module.bucket }` with `lifecycle { destroy = false }`. Expect every resource of `module.bucket` planned as a forget, and the drift check to pass.
4. Read step 1's version again, and expect the same.
5. Roll forward as the steps above say, restoring the block, the output and the tests, with one `import` block for each address step 3 detached, each with `id = "ithildin-runtime-paper"`. Expect each planned as an import with no change, the store check to pass with no override, and the drift check to pass.
6. Read step 1's version again, and expect the same.

Record it with `ithildin drill record --account paper1 --drill store-rollback --session <YYYY-MM-DD> --outcome held|failed --note <what it showed>`, naming the session whose plan step 1 read. A note says which step failed, if one did, and names no key or version.

### Guard each runtime account from the management account

A role's own policy cannot refuse the account's administrator or its root user, so the broker key needs a refusal that binds both. A service control policy does, because AWS Organizations applies it to every principal in a member account. `infra/organization/<environment>.json` holds the policy for each runtime account. It refuses the broker path to every principal but that environment's execution role, and refuses the routes that would let someone act as execution. [What guards the key inside each environment's account](architecture/07-deployment.md#what-guards-the-key-inside-each-environments-account) gives the reasoning, and `tests/test_service_control_policies.py` evaluates each file in the required `test` check. Shadow's and paper's accounts are also to hold a second policy, once the owner attaches it by [Attach the protected stores' policy](#attach-the-protected-stores-policy). It comes from `infra/organization/protected-stores/<environment>.json`, refuses changes to the runtime bucket's journal, controls and settings, as [Put an account's file in place](#put-an-accounts-file-in-place) says, and `tests/test_protected_store_policies.py` evaluates it.

No OpenTofu configuration applies these files, because OpenTofu would need a state bucket in the management account, which holds nothing else. So no plan shows what an update changes, and each step below reads the attached policy back and compares it with the file.

#### Where these steps run

Every step that creates, changes, attaches or detaches a policy runs in AWS CloudShell, a shell in the browser, signed in to the management account's console as its root user with its MFA device. The `ithildin-owner` user holds no Organizations action, and agent sessions on the owner's login reach that user. So no credential an agent session holds can detach or edit a policy, as long as the root user stays out of every agent's reach. Five things keep it there, for these steps and for every other sign-in to the management account as its root user, such as the one that creates an account in each environment's setup.

1. The root user's MFA device is one no agent on the laptop can use, such as a security key that needs a touch, or a phone that is not mirrored to or controlled from the laptop, and no password manager on the laptop fills the root password together with its code.
2. Before signing in, stop every agent session on the laptop, whatever it is signed in as, and every process one started, and quit every app an agent runs in. Let any `ithildin switch pull` or `ithildin strategy off` an agent started return first, and read its last line, because only that line says whether to cancel at the broker's own console. An agent running beside the sign-in could reach it in ways no browser setting closes, such as by driving the screen, by scripting the browser or by reading what the browser keeps.
3. Sign in in a private window of a browser that no agent's extension runs in. A private window writes no cookies to disk.
4. Before leaving the keyboard, and once the steps end, sign out of the console and quit that browser, because its private windows share one session until the last one closes. Start no agent session before then, and on paper not before the hold that a change or a detach names has ended either. A first attach names no hold. Where such a hold outlasts the owner's time at the keyboard, step 3 of [Change an account's service control policy](#change-an-accounts-service-control-policy) says what to pull first.
5. An `aws login` session on the laptop as the management account's root user, or as any principal there that may change a policy, is opened only while no agent session runs, and closed by `aws logout --profile <that profile>` before any agent session starts again, because its cache under `~/.aws/login/cache/` can mint fresh credentials until the session ends.

While agents are stopped, anything an agent holding the operator's role would do falls to the owner by hand. The alarms, the dead-man check, the deploys a merge starts and the nightly promotion to paper keep running. The price is a root sign-in for every change, which CloudTrail records in the management account. The reads of the broker key and the key-read drill run on the laptop, under the owner's login.

Fetch the files at the tip of `main` into a new folder each time, so the policy put in place is one a review read and no file is left from an earlier session. Any line `no <name>.json` means stop. A CloudShell session that ends, as one left idle for 20 to 30 minutes does, keeps only its home folder, so it is reopened in the same Region and this block runs again at the same commit before the next step, with its `commit=` line replaced by `commit=$(cat "$HOME/commit")`, which the block saved.

```bash
cd "$(mktemp -d)"
commit=$(curl -fsSL https://api.github.com/repos/l3a0/ithildin-runtime/commits/main | jq -r .sha)
echo "$commit" > "$HOME/commit"
for f in test shadow paper; do curl -fsSL "https://raw.githubusercontent.com/l3a0/ithildin-runtime/$commit/infra/organization/$f.json" -o "$f.json" || echo "no $f.json"; done
```

Run `aws organizations list-roots --query 'Roots[0].PolicyTypes'` once. Where it does not list `SERVICE_CONTROL_POLICY` as `ENABLED`, run `aws organizations enable-policy-type --root-id "$(aws organizations list-roots --query 'Roots[0].Id' --output text)" --policy-type SERVICE_CONTROL_POLICY`. That attaches AWS's `FullAWSAccess` policy to every account, which changes nothing a principal may do.

#### Every kill switch pull in these steps

An account has one kill switch, and each pull stands in it as an entry under its own name. A clear by name ends only that entry, and deletes the switch only where no other entry stands, so a clear made for these steps never releases a stop someone pulled for another cause. An environment's kill switch means one pull for each account `ithildin status` lists for it, today `paper1` or `shadow1`. Every pull these steps call for, a pull again included, keeps three rules.

1. Pull with [`ithildin switch pull`](#ithildin-switch-pull---account-a---name-n), with a `--name` that names the step and a `--reason` that says what ends the cause, since `ithildin status` shows that reason to whoever reads the switch next. A condition the clear waits on goes in that reason. Do at once what the output says to do meanwhile at the broker's own console or by writing the switch by hand.
2. Clear that name once the step ends, with [`ithildin switch clear`](#ithildin-switch-clear---account-a---name-n---reason-why), then read `ithildin status --account <a>` for what else stands. Clear it only where the pull's line says execution's cancels are done, or the journal holds `switch_done` naming the pull. Where the line names the broker's console instead, cancel there what still rests, leave the entry, and pull again under the same name in a session that is open and not yet at its [cancel cutoff](architecture/06-runtime.md#the-cancel-cutoff), this one where it still is. That pull's pass looks up each order cancelled at the console and settles it. Where the clear says the switch stays pulled, it stays pulled for the entries the line names, and those are not this step's to clear. Where the step put a `broker-key` file on paper's account, pull again under the name that stands, in an open session, once the drill passes, and clear it only on that pull's line. The drill reads the key as every role but execution's, and execution reads its key afresh for each pull and can cancel nothing without it. A pull made during a session, under whatever name, is cleared only once the send of each decision already due has ended, because a send still running goes on once the switch is clear and can leave its own leg alone. Each has ended once `ithildin status`'s `stage execution/send` line names the newest decision due, because a send starts once the one before it has a stored result, and a stored result stops any order its decision has left to send. The lines of the stages before the send do not show it, since those finish first. Where no line will come, each has ended once no running instance can still make a send, as where the old VM has ended and every instance on the new one came up halted.
3. Where a session that made a pull has ended, the owner clears its entry, or on shadow and paper the operator does. Only the owner clears `unnamed`.

#### Put an account's file in place

Every attach, change and re-attach below runs these five steps, so one procedure is the one drilled. Each starts by typing the environment, never by reusing one left in the shell. Each may run at any time, and [A policy put in place during one of paper's sessions](#a-policy-put-in-place-during-one-of-papers-sessions) says which pulls paper's kill switch first. A detach in [Detach a policy that refuses too much](#detach-a-policy-that-refuses-too-much) may run at any time, because its first step stops agent sessions on paper and, for `broker-key`, pulls the switch. So may the put-back after a failed drill in [Change an account's service control policy](#change-an-accounts-service-control-policy), because it updates a policy whose account step 5 has already read back. Inside one of paper's sessions, where paper has a broker, a put-back of `broker-key` pulls paper's switch first, under [the rule for every pull in these steps](#every-kill-switch-pull-in-these-steps), and clears it as the detach's step 1 says once a drill passes.

Each account on shadow and paper is to hold two of these policies, and test the first alone.

1. `broker-key`, from `infra/organization/<e>.json`, refuses the broker key to all but the environment's execution role.
2. `protected-stores`, from `infra/organization/protected-stores/<e>.json`, refuses changes to the runtime bucket's journal, controls and settings to every principal of the account but the owner, and spares the journal's writers only their journal writes. One that refuses too much refuses one of the journal's writers a journal write, and the account halts.

Each policy has its own drill and its own order of attaches. [Attach each account's service control policy](#attach-each-accounts-service-control-policy) attaches `broker-key`, and [Attach the protected stores' policy](#attach-the-protected-stores-policy) attaches `protected-stores`, whose drill is [Drill writing the protected stores](#drill-writing-the-protected-stores). [Change an account's service control policy](#change-an-accounts-service-control-policy) and [Detach a policy that refuses too much](#detach-a-policy-that-refuses-too-much) say what differs for each.

1. **Name the environment, the policy and its account.** Type `e=<test, shadow or paper>` and `p=<broker-key or protected-stores>`. Run `aws organizations list-accounts --query 'Accounts[].[Name,Id]' --output text`, and set `account=<that environment's account id>`. Run `aws organizations describe-account --account-id "$account" --query Account.Name --output text`, and stop unless it names the `<e>` environment's account, so a mistyped `e` or id stops here. No account's id enters a file or an issue.
2. **Create the policy, or update it to the file.** The first line finds the policy by its name, and reads `broker-key` where `p` is unset, as in a shell reopened by a step that sets only `e`, `account` and `policy`. The second picks the file, and fetches the `protected-stores` one at the commit [Where these steps run](#where-these-steps-run) saved. A line that ends in `stop`, as test prints for `protected-stores`, means stop, and the third line then sends nothing. The file is sent minified, because AWS caps a service control policy at 10,240 characters and counts the spaces the CLI sends.

   ```bash
   policy=$(aws organizations list-policies --filter SERVICE_CONTROL_POLICY --query "Policies[?Name=='ithildin-$e-${p:-broker-key}'].Id" --output text)
   file=; what=; case "${p:-broker-key}" in broker-key) file="$e.json"; what="Refuses $e's broker key to all but its execution role";; protected-stores) file="protected-stores-$e.json"; what="Refuses changes to $e's protected stores to all in the account but their writers"; curl -fsSL "https://raw.githubusercontent.com/l3a0/ithildin-runtime/$(cat "$HOME/commit")/infra/organization/protected-stores/$e.json" -o "$file" || { rm -f "$file"; echo "no $file: stop"; };; *) echo "no such policy: stop";; esac
   if [ ! -s "$file" ]; then echo "no file to send: stop"; elif [ -z "$policy" ]; then policy=$(aws organizations create-policy --type SERVICE_CONTROL_POLICY --name "ithildin-$e-${p:-broker-key}" --description "$what" --content "$(jq -c . "$file")" --query Policy.PolicySummary.Id --output text); else aws organizations update-policy --policy-id "$policy" --content "$(jq -c . "$file")" >/dev/null; fi
   ```

3. **Read the content back, and stop unless it prints `same`.** On paper, before stopping, record the line that step 5's last case asks for. Where a reopened shell never ran step 2's second line, the comparison reads `<e>.json`, the broker key's file.

   ```bash
   diff <(aws organizations describe-policy --policy-id "$policy" --query Policy.Content --output text | jq -cS .) <(jq -cS . "${file:-$e.json}") && echo same
   ```

4. **Attach it.** Run `aws organizations attach-policy --policy-id "$policy" --target-id "$account"`. On an account that already holds it, the answer is `DuplicatePolicyAttachmentException`, which changes nothing. Go on to step 5 after any answer, because its listings show whether the policy is attached.
5. **Read the attachment back.** The first listing below should print one name, the `<e>` environment's account as step 1's list names it, and the second should print `FullAWSAccess`, `ithildin-<e>-broker-key`, and on shadow and paper once it is attached, `ithildin-<e>-protected-stores`. Go through the cases below in order, the first listing's before the second's, and act on the first that fits before going on.

   ```bash
   aws organizations list-targets-for-policy --policy-id "$policy" --query 'Targets[].Name' --output text
   aws organizations list-policies-for-target --target-id "$account" --filter SERVICE_CONTROL_POLICY --query 'Policies[].Name' --output text
   ```

   1. An account name in the first listing other than the `<e>` environment's, alone or beside it, means the policy reached the wrong account, where `broker-key` refuses that account's execution role its key, and `protected-stores` refuses that account's principals the creation of an access point and changes to another environment's bucket. For each such account:
      1. Where `p` is `broker-key` and that account has a broker, pull its kill switch by [`ithildin switch pull`](#ithildin-switch-pull---account-a---name-n), with `--name policy-wrong-account` and `--reason "step 5.1 of Put an account's file in place: ithildin-<e>-<p> reached this account; ends once the policy is detached from it and execution's cancels are done"`, under [the rule for every pull in these steps](#every-kill-switch-pull-in-these-steps).
      2. Set `wrong=<that account's id>` from step 1's list and print `aws organizations describe-account --account-id "$wrong" --query Account.Name --output text`. Stop unless it prints the name the first listing showed, and stop if it names the `<e>` environment's account, because a mistyped id would detach this account's own policy with no hold in place. Where it stops, leave any switch the step pulled as it is, and record on [#479](https://github.com/l3a0/ithildin-runtime/issues/479) for the owner that the policy reached that environment's account and stays attached there, naming the policy and no account id. The account's `policy-wrong-account` entry, where the first item pulled one, stays until the policy is detached from that account and the fourth item clears it. On paper, before stopping, record the line this step's last case asks for.
      3. Run `aws organizations detach-policy --policy-id "$policy" --target-id "$wrong"`, and record it on [#479](https://github.com/l3a0/ithildin-runtime/issues/479), naming the policy and the environment of the account it reached, and no account id.
      4. Where the first item pulled a switch, clear its `policy-wrong-account` entry once the measured minutes have passed and execution has journaled `switch_done` naming the pull, under the second rule of [Every kill switch pull in these steps](#every-kill-switch-pull-in-these-steps). Where the pull's line did not say so, that rule says when to pull again. Where the second pull's line says neither, as past the cancel cutoff on shadow, leave the entry, and tell the owner what it says.

      A policy on the wrong account holds no agent session back once the owner has signed out and quit the browser, because the account's own policy was never detached. Then set `account` to the `<e>` environment's own id from step 1's list, check it as step 1 does, and run steps 4 and 5 again.
   2. A first listing that does not name the `<e>` environment's account, or a second that lacks `ithildin-<e>-<p>`, means the attach did not land. Stop, and record it on [#479](https://github.com/l3a0/ithildin-runtime/issues/479) for the owner, naming the policy and the environment, and no account id. On paper, before stopping, record the line this step's last case asks for.
   3. A policy name in the second listing other than those step 5 expects means another policy is attached to this account. Then stop, detach nothing, and record it on [#479](https://github.com/l3a0/ithildin-runtime/issues/479) for the owner, naming the policy and no account id. On paper, before stopping, record the line this step's last case asks for.
   4. On paper, once step 5 names paper's account alone, or once step 3 or step 5 stops the steps, record on [#479](https://github.com/l3a0/ithildin-runtime/issues/479) a dated line that paper's file was put in place, naming the policy, `ithildin-paper-broker-key` or `ithildin-paper-protected-stores`, and saying whether it was an attach, a change, a re-attach or step 4.1's put-back of [Change an account's service control policy](#change-an-accounts-service-control-policy), and whether step 3 printed `same` and step 5 listed the expected names, naming no account id.

To undo a change, fetch the files at the commit before the merge instead of the tip, by running [Where these steps run](#where-these-steps-run)'s block with its `commit=` line set to that commit, check that commit is on `main` with `curl -fsSL "https://api.github.com/repos/l3a0/ithildin-runtime/compare/main...$commit" | jq -r .status`, and, for the undo's own commit, stop unless it prints `behind`, and put that file in place by [Change an account's service control policy](#change-an-accounts-service-control-policy), with its comparison, its hold on agent sessions and its drill, because an earlier commit's file may never have been put in place or drilled. A policy's first version has no earlier file, so its only way back is the detach.

#### A policy put in place during one of paper's sessions

A policy that refuses too much can stop execution cancelling, and step 5 of [Put an account's file in place](#put-an-accounts-file-in-place) sees a policy on the wrong account only after it is attached. So between 09:00 and 17:30 New York time on one of paper's session days, three cases differ.

**Table:** What a policy put in place during one of paper's sessions needs first

| The policy | What it needs first | Why |
| --- | --- | --- |
| `broker-key`, for any environment | Pull paper's kill switch | On paper's account, by plan or by mistake, it can refuse execution its key, and then execution can neither send nor cancel |
| `protected-stores`, for paper | Pull paper's kill switch | It can refuse execution its journal, and execution journals each cancel before it sends it |
| `protected-stores`, for shadow | Nothing | On paper's account by mistake, it refuses no write of paper's journal. On its own account it can halt shadow, whose orders are simulated |

The pull takes four steps, and one pull covers every attach made while it stands.

1. **Pull the switch before step 2 of [Put an account's file in place](#put-an-accounts-file-in-place)**, once agent sessions are stopped, with [`ithildin switch pull`](#ithildin-switch-pull---account-a---name-n) and `--name policy-change`, under [the rule for every pull in these steps](#every-kill-switch-pull-in-these-steps). A put-back that has pulled `policy-put-back` needs no `policy-change` pull too.
2. **Go on only once no order rests.** Either the pull's line says execution's cancels are done, or the broker's own console shows no open order. Then look at the open positions there, because a leg left alone stays alone, and closing one is the owner's decision.
3. **Put the file in place, and take the steps after it as they are written.** Where its drill falls during the session, the switch keeps new orders back until the drill has judged the file.
4. **Clear `policy-change`** under the second rule of that section, once the file is judged. For `broker-key` on paper, that is when the change's step 4 ends the hold, or when the three commands after a first attach pass. For `broker-key` on test or shadow, it is when step 5 lists the expected names. For `protected-stores`, it is when its drill leaves the policy attached. Where `broker-key` was detached instead, leave the entry until [Detach a policy that refuses too much](#detach-a-policy-that-refuses-too-much) ends. Where `protected-stores` was, clear the entry once that section's step 3 has cleared the halts the policy left, because the detach lets the journal's writers through again.

The price is that paper sends no new order from the pull to the clear, so a decision that falls due meanwhile is missed. A file that lands on paper by mistake still refuses execution its key until the policy is detached, so execution reads no account then, and no loss stop works.

#### Attach each account's service control policy

Attach test's first, then paper's, then shadow's. Test holds no key, so its attach and a drill of the way back risk nothing. Paper's drill reads paper's key from shadow's account, which shows paper's refusal only while shadow's account holds no policy of its own, as [The drill's read from another account once both accounts hold a policy](#the-drills-read-from-another-account-once-both-accounts-hold-a-policy) says. Each may run at any time. During one of paper's sessions, test's and shadow's attaches pull paper's kill switch first as paper's own does, as [A policy put in place during one of paper's sessions](#a-policy-put-in-place-during-one-of-papers-sessions) says.

1. **On test, drill the way back.** From the laptop, read test's broker path, which holds nothing.

   ```bash
   aws ssm get-parameter --name /ithildin/test/broker/key --profile ithildin-test
   ```

   1. Before the attach, expect `ParameterNotFound`, because the test account's owner role may read its own parameters.
   2. Put test's file in place. Repeat the read each minute until it answers `AccessDeniedException`, and note the minutes.
   3. Run `aws organizations detach-policy --policy-id "$policy" --target-id "$account"` in CloudShell. Repeat the read each minute until it answers `ParameterNotFound`, and note the minutes.
   4. Put test's file in place again, which runs `update-policy` on a detached policy, as a re-attach after a detach does. Repeat the read until it answers `AccessDeniedException`.
   5. While it is attached, change it to content that refuses nothing, as a loosening change would, with `aws organizations update-policy --policy-id "$policy" --content '{"Version":"2012-10-17","Statement":[{"Effect":"Allow","Action":"*","Resource":"*"}]}'`. Repeat the read until it answers `ParameterNotFound`.
   6. Put test's file in place again, as the undo of a change does. Repeat the read until it answers `AccessDeniedException`.

   A CloudShell session that ended during the reads is reopened in the same Region, the files are fetched again as [Where these steps run](#where-these-steps-run) says, and `e`, `account` and `policy` are set again by steps 1 and 2's first line of [Put an account's file in place](#put-an-accounts-file-in-place) before the next command.

   Record the five answers and the minutes each took on [#479](https://github.com/l3a0/ithildin-runtime/issues/479), naming no account id. The longest of them is the wait below in a detach, and a change waits twice it.
2. **On paper, run the drill's first step before the attach**, and note which lines start `service-linked`. Expect the owner's role and the session's five reads to fail and `exit 1`, because nothing refuses the owner's role yet. Paper's attach follows step 2 of [Set paper up, before the merge that adds its apply job](#set-paper-up-before-the-merge-that-adds-its-apply-job), which applies paper's bootstrap and so makes execution's role. Where it prints anything else, do not attach, and go by the line.
   1. `unrun: the account holds no role ithildin-paper-execution` means the `ithildin-paper` profile reaches some other account, or paper's bootstrap has not been applied. Compare `aws sts get-caller-identity --profile ithildin-paper --query Account --output text` with paper's id in step 1's list of [Put an account's file in place](#put-an-accounts-file-in-place), fix the profile or apply the bootstrap, and run it again.
   2. Any other line starting `unrun`, or a `FAILED` line that got no answer, as [Drill reading the broker key](#drill-reading-the-broker-key) lists, is fixed as the line names, such as by `aws login --profile ithildin-owner`, and run again. So is a run with no `unrun` line and no line starting `held: every IAM user is simulated`, after pulling `main`.
   3. A line that comes back after its fix, or any other line, is recorded on [#479](https://github.com/l3a0/ithildin-runtime/issues/479) for the owner. Leave an IAM user's name out of it, as [Drill reading the broker key](#drill-reading-the-broker-key) says.

   ```bash
   uv run --locked --extra ithildin python -m ithildinruntime.runtime.key_read inside --environment paper --profile ithildin-paper; echo "exit $?"
   ```

3. **Put paper's file in place.**
4. **Wait the minutes the test drill measured, then run the drill's three commands for paper**, before shadow's attach. The third reads paper's key from marketlake's account, as step 3 of [Drill reading the broker key](#drill-reading-the-broker-key) says, and first checks that marketlake's account lets each of its three reads through.

   ```bash
   uv run --locked --extra ithildin python -m ithildinruntime.runtime.key_read inside --environment paper --profile ithildin-paper; echo "exit $?"
   paper=$(aws sts get-caller-identity --profile ithildin-paper --query Account --output text)
   uv run --locked --extra ithildin python -m ithildinruntime.runtime.key_read outside --environment paper --key-account "${paper:?}" --profile ithildin-shadow; echo "exit $?"
   uv run --locked --extra ithildin python -m ithildinruntime.runtime.key_read outside --environment paper --key-account "${paper:?}" --profile marketlake-key-read-drill --probe-own-account; echo "exit $?"
   ```

5. **Put shadow's file in place**, only after the latest paper run meets all three conditions of [What the drill after an attach shows](#what-the-drill-after-an-attach-shows), because once shadow's policy is attached, the second command's read from shadow no longer shows paper's own refusal. Where the run checked nothing, run it again as [Drill reading the broker key](#drill-reading-the-broker-key) says, and where the run after a fix prints the same line again, stop, and record it on [#479](https://github.com/l3a0/ithildin-runtime/issues/479) for the owner, and on [#324](https://github.com/l3a0/ithildin-runtime/issues/324) too where step 3 of [Drill reading the broker key](#drill-reading-the-broker-key) sends it there. Where it failed, stop, and record the run on [#479](https://github.com/l3a0/ithildin-runtime/issues/479) for the owner.

#### What the drill after an attach shows

The owner, by [Give paper its broker key and open its account](#give-paper-its-broker-key-and-open-its-account), writes paper's key, and every later write of it, a rotation included, only right after a run of paper's three drill commands that meets all three conditions below, and only while no hold from [Change an account's service control policy](#change-an-accounts-service-control-policy) or [Detach a policy that refuses too much](#detach-a-policy-that-refuses-too-much) stands. A run made just before the write checks the policy in force at that moment. So a put-in-place, a detach, or a failed read in another environment's drill since an earlier passing run cannot slip past it. The three conditions are:

1. the latest line that the owner's login posted on [#479](https://github.com/l3a0/ithildin-runtime/issues/479) saying paper's `ithildin-paper-broker-key` file was put in place says step 3 printed `same` and step 5 listed the expected names;
2. every line the drill's three commands print starts `held` or `service-linked`, which leaves out `exit` lines and anything uv prints, none starts `FAILED` or `unrun`, and the first command prints a line starting `held: every IAM user is simulated`, which a checkout older than the check that lists users never prints;
3. each of the three commands ends `exit 0`.

Record every run on [#479](https://github.com/l3a0/ithildin-runtime/issues/479), naming no account id and no IAM user's name. Any other result goes there for the owner, and the key waits. A line no run can settle prints again on every run, so once the owner rules on one, the key still waits for a run that meets all three, which comes only once a fix stops that line from printing. A run that fails within the measured minutes is run once more before it counts. A pass shows only that the content then in force refuses the reads, so a drill after an update to an attached policy waits twice the measured minutes, as [Change an account's service control policy](#change-an-accounts-service-control-policy) says.

Two results also go on [#324](https://github.com/l3a0/ithildin-runtime/issues/324), which owns the simulator check.

- A line that started `service-linked` before the attach starts `held` after it. The check judges such a role by its own policies alone, so the line moved for some other cause, such as AWS changing the role's policy or how its simulator judges one, or the check running from a commit older than the one that judges it so.
- The session's five reads hold, and only the simulator's line for the owner's role fails.

A line starting `unrun` that step 3 of [Drill reading the broker key](#drill-reading-the-broker-key) sends to [#324](https://github.com/l3a0/ithildin-runtime/issues/324) goes there too.

#### The drill's read from another account once both accounts hold a policy

Each policy refuses the broker path in every account, not only its own, so a principal in an account that holds its policy is refused another account's key by its own account's policy. Once shadow's policy is attached, the drill's read of paper's key from shadow prints `held` whatever paper allows, and once test's is attached, the same holds for the read of shadow's key from test. A later run of that read then shows the calling account's refusal, not the key's account's, and its record says so. [#324](https://github.com/l3a0/ithildin-runtime/issues/324) owns telling the two refusals apart. The read from marketlake's account, step 3 of [Drill reading the broker key](#drill-reading-the-broker-key), still shows the key's account's own refusal, because marketlake's account holds none of these policies and lets its drill role's read through, which that step checks before it reads.

#### Attach the protected stores' policy

`ithildin-<e>-protected-stores` goes on shadow's account first, then paper's. Test takes none, because its bucket holds only regenerable blobs. Shadow holds no broker key and trades with a simulated broker, so a mistake that halts it costs no money, and shadow drills the way back. Each may run at any time. During one of paper's sessions, paper's attach pulls paper's kill switch first, as [A policy put in place during one of paper's sessions](#a-policy-put-in-place-during-one-of-papers-sessions) says. Each wait below is the minutes test's drill measured in step 1 of [Attach each account's service control policy](#attach-each-accounts-service-control-policy), because both policies are service control policies of one organization.

1. **On shadow, run [Drill writing the protected stores](#drill-writing-the-protected-stores) with `--before-attach`.** Go on only where it held.
2. **Put shadow's file in place**, with `p=protected-stores` in step 1 of [Put an account's file in place](#put-an-accounts-file-in-place).
3. **Wait the measured minutes, and run the drill without `--before-attach`.** Judge it by the `protected-stores` outcomes of step 2 under [Change an account's service control policy](#change-an-accounts-service-control-policy), whose retry and deadline apply. Go on to step 4 only where it held. Where those outcomes keep the policy attached after runs naming only `let through`, stop here. Once the fixed file merges, put it in place by [Change an account's service control policy](#change-an-accounts-service-control-policy), and go on at step 4 once its drill holds. Do the same after a `refused` line, once the fixed file is attached again.
4. **Drill the way back on shadow.**
   1. Detach shadow's policy by steps 2 and 3 of [Detach a policy that refuses too much](#detach-a-policy-that-refuses-too-much).
   2. Read the drill that step 3 runs. Expect it to fail with every line naming only `let through`, because nothing refuses those writes once the policy is detached, and no line naming `refused`.
   3. Put shadow's file in place again, wait the measured minutes, and run the drill again. Expect it to hold.
5. **On paper, run the drill with `--before-attach`.** Go on only where it held.
6. **Put paper's file in place**, with `p=protected-stores`.
7. **Wait the measured minutes, and run the drill without `--before-attach`, before paper's next session, or at once after the wait where a session is open.** Where a line names `refused`, detach at once by [Detach a policy that refuses too much](#detach-a-policy-that-refuses-too-much), because paper halts at its next journal write, in the session that is open or the next one. Where it checked nothing, fix what the line names and run it again. Where every `FAILED` line names only `let through`, run it again after twice the measured minutes, and where it again names only `let through`, keep the policy attached, because step 5's `--before-attach` run held and no run refuses a writer. Record the run as [Drill writing the protected stores](#drill-writing-the-protected-stores) says, note it on [#479](https://github.com/l3a0/ithildin-runtime/issues/479) for the owner beside that record, and fix the file on a branch. Otherwise judge that run as this step says. Where no run has either held or named only `let through` by the measured minutes plus 15 minutes before paper's next session, or within 15 minutes of that wait's end where a session is open, detach the same way, and attach it again by step 4 of [Detach a policy that refuses too much](#detach-a-policy-that-refuses-too-much). Where it holds, the attach is done.

Record each run as [Drill writing the protected stores](#drill-writing-the-protected-stores) says.

#### Change an account's service control policy

A merge that changes `infra/organization/<e>.json` or `infra/organization/protected-stores/<e>.json` reaches the account only when the owner puts it in place, at any time. During one of paper's sessions, [A policy put in place during one of paper's sessions](#a-policy-put-in-place-during-one-of-papers-sessions) says which changes pull paper's kill switch first.

1. Fetch the files, at the tip of `main`, or for an undo at the earlier commit as the undo paragraph in [Put an account's file in place](#put-an-accounts-file-in-place) says. Type `e`, and `p=protected-stores` where the change is to that policy, and set `account`, `policy` and `file` by step 1 and step 2's first two lines of [Put an account's file in place](#put-an-accounts-file-in-place). The second line only picks the file and fetches it, and sends nothing.
2. Save the content in force, then compare it with the file, one line of JSON per line. The copy goes in the home folder, because CloudShell ends a session left idle for 20 to 30 minutes, as [its limits page](https://docs.aws.amazon.com/cloudshell/latest/userguide/limits.html) says, and keeps only the home folder, and step 4's wait can run that long. A session that ended is reopened in the same Region, because CloudShell keeps a home folder for each Region. The files are fetched again as [Where these steps run](#where-these-steps-run) says, `e`, `account` and `policy` are set again as step 1 says, and the procedure resumes at the step that was interrupted. Step 2 never runs again once step 3 has run, because it would save the new file over the earlier one. A session that ends during step 4.1 resumes at its `cp`, so the saved copy is in the new folder before the five steps run. The output is what the change does, and stands in for a plan. Stop on anything the merge does not mean.

   ```bash
   aws organizations describe-policy --policy-id "$policy" --query Policy.Content --output text | jq -S . > "$HOME/previous-$e-${p:-broker-key}.json"
   diff "$HOME/previous-$e-${p:-broker-key}.json" <(jq -S . "${file:-$e.json}")
   ```

3. **Put the file in place.** On paper, first stop every agent session on the owner's login, for every account. None runs from then until step 4 ends the hold, no new key is written until then, and meanwhile anything an agent holding the operator's role would do, pulling or clearing any account's kill switch and switching a strategy off among it, falls to the owner by hand. The alarms, the dead-man check, the deploys a merge starts and the nightly promotion to paper keep running. Where the hold has not ended when the owner leaves the keyboard, and paper has a broker, the owner first pulls paper's kill switch by [`ithildin switch pull`](#ithildin-switch-pull---account-a---name-n) with `--name policy-hold`, under [the rule for every pull in these steps](#every-kill-switch-pull-in-these-steps), so that no stop waits on an owner who is away, and clears that entry once the hold ends, as step 1 of [Detach a policy that refuses too much](#detach-a-policy-that-refuses-too-much) says for clearing. The drill waits twice the measured minutes, because until an update takes effect the drill reads the content it replaced, and the measured minutes are one sample.
4. On paper, wait twice the measured minutes, run the three commands of step 4 of [Attach each account's service control policy](#attach-each-accounts-service-control-policy), and record the run as [What the drill after an attach shows](#what-the-drill-after-an-attach-shows) says, reading the second command's read from shadow as [The drill's read from another account once both accounts hold a policy](#the-drills-read-from-another-account-once-both-accounts-hold-a-policy) says. Judge together every run since step 3, or, where the first outcome below says to judge from a later run, every run since that one. Of the four outcomes below, the first that fits applies, in the order they are listed. The hold stays until a pass lifts it or the owner rules.

   - **A read was let through.** A `FAILED` line reads `it was allowed` or `answered ParameterNotFound`, or names the simulator's decision `allowed`, as in `by IAM's simulator: allowed ssm:GetParameter on`. The file then refuses too little, because the drill checks only that every role but execution's and every IAM user is refused, and some role or user may already read the key. Keep the hold, and record the run on [#479](https://github.com/l3a0/ithildin-runtime/issues/479). Where the policy stayed attached since the last drill recorded there for this account before step 3, and that drill passed, the content replaced was content that passed, so the read comes from the new file, and step 1 below runs at once. Otherwise a run made before the update takes effect lets a read through too, as on a re-attach, which replaces a detached policy that refuses nothing, or on a change after a first attach or a step 4.2 that did not pass. So first wait twice the measured minutes again and run once more. Go to step 1 below only where that run lets a read through too, and otherwise judge from that run on, as if it were the first. Never detach then, because a detach refuses nothing at all.
   - **A line no run can settle.** A `FAILED` line names `its widest policies`, `no decision on` or `left out a decision`, or reads `answered` with any code but `ThrottlingException` or `no answer`. Such a line says the simulator could not judge a role or a user, or a read got an answer the drill does not know, and a later run would not explain it. Keep the hold, record every run on [#479](https://github.com/l3a0/ithildin-runtime/issues/479) for the owner, and a line naming `its widest policies`, or a repeated `unrun` line that step 3 of [Drill reading the broker key](#drill-reading-the-broker-key) sends there, on [#324](https://github.com/l3a0/ithildin-runtime/issues/324) too, leaving out an IAM user's name, as [Drill reading the broker key](#drill-reading-the-broker-key) says. The hold ends with the owner's ruling there, and the steps below run only if the owner rules that the file refuses too little.
   - **It checked nothing.** The latest run holds a line that starts `unrun`, or a `FAILED` line that got no answer, as `answered no answer`, `answered ThrottlingException`, `the simulator gave no answer` or `could not be read or simulated` do. So does a latest run with one of the three commands printing no `exit` line, or one that prints no `FAILED` line and ends with anything but `exit 0`, such as after the owner's sign-in expired during the wait or after a crash. So does a latest run whose first command prints no `unrun` line and no line starting `held: every IAM user is simulated`, which a checkout older than the check that lists users gives. Fix what the line names, such as by `aws login --profile ithildin-owner`, or, where the first command printed no `unrun` line and no users line, pull `main`, and run the drill again. Where the run after a fix prints the same line again, or again prints neither, that counts as a line no run can settle.
   - **It passes.** Each of the latest run's three commands ends `exit 0`, and no run judged together printed a line of the first two outcomes. The hold lifts, and the steps below do not run.

   1. **Where the file refuses too little, put the earlier file back at once.** Inside one of paper's sessions, where paper has a broker, pull paper's switch first with `--name policy-put-back`, under [the rule for every pull in these steps](#every-kill-switch-pull-in-these-steps), and clear that entry as step 1 of [Detach a policy that refuses too much](#detach-a-policy-that-refuses-too-much) says once a drill on paper passes, in step 4.2 or in the change that later puts the fixed file in place. Put it back with `cp "$HOME/previous-$e-${p:-broker-key}.json" "${file:-$e.json}" || echo "no saved copy: stop"`, and where it prints `stop`, fetch the earlier commit's files instead by the block in [Where these steps run](#where-these-steps-run), with its `commit=` line set to the commit before the merge, or on an undo to the merge the undo reverses, whose file was in force before it, check that commit is on `main` as the undo paragraph in [Put an account's file in place](#put-an-accounts-file-in-place) says, which prints `behind`, or `identical` where that merge is still `main`'s tip, and do not run step 2 again. Then run the five steps of [Put an account's file in place](#put-an-accounts-file-in-place). The saved copy is, after a change, the content that was in force, and after a re-attach, the content that was detached. A fetched file may never have been in force. Either way step 4.2's drill decides it. Either may refuse something it should not, such as execution's key, in which case execution halts each decision rather than trading, under the row "The broker key cannot be read" in [Alarms on the order path](halts-and-drills.md#alarms-on-the-order-path).
   2. **Wait twice the measured minutes, and run, record and judge the drill again** by step 4's outcomes, counting only the runs since step 1 above. Where it passes, the hold lifts. Where it checked nothing, run it again. Any other outcome keeps the hold and goes on [#479](https://github.com/l3a0/ithildin-runtime/issues/479) for the owner, and never back to step 1 above.
   3. **Fix the file on a branch.**

For `protected-stores`, steps 3 and 4 differ, because that policy guards no key and binds no agent session, whose role the owner's is, and every statement spares the owner's role.

1. Step 3 pulls no `policy-hold`, and during one of paper's sessions paper's change still pulls `policy-change` first, as [A policy put in place during one of paper's sessions](#a-policy-put-in-place-during-one-of-papers-sessions) says. No agent session waits on it once the owner has signed out and quit the browser. The five rules of [Where these steps run](#where-these-steps-run) still hold for the sign-in itself, so every agent session is stopped before it, as for any root sign-in. Before it, run [Drill writing the protected stores](#drill-writing-the-protected-stores) with `--before-attach` from a checkout of the merge, and go on only where it held.
2. Step 4 waits twice the measured minutes and runs that drill without `--before-attach`, on the environment changed, in place of the broker key's three commands, and step 4.1's put-back does not run. Of these outcomes, the first that fits applies, and none puts an earlier file back.
   - **A line naming `refused`.** The file stops one of the journal's writers, which halts the account at its next journal write. Detach at once by [Detach a policy that refuses too much](#detach-a-policy-that-refuses-too-much), whose step 3 clears the halts, then fix the file on a branch and attach it again by that section's step 4.
   - **It checked nothing.** Fix what the line names and run again. Where no run has either held or named only `let through` by the measured minutes plus 15 minutes before paper's next session, or within 15 minutes of that wait's end where a session is open, detach as for a `refused` line, because an unchecked file may refuse a writer. Attach it again by step 4 of [Detach a policy that refuses too much](#detach-a-policy-that-refuses-too-much).
   - **Every `FAILED` line names only `let through`.** The update has not taken effect, or the file refuses too little. Wait twice the measured minutes and run once more. Where it again names only `let through`, keep the policy attached, because the `--before-attach` run held on this file, no run refuses a writer, and a detach refuses nothing at all. Record the run as [Drill writing the protected stores](#drill-writing-the-protected-stores) says, note it on [#479](https://github.com/l3a0/ithildin-runtime/issues/479) for the owner beside that record, and fix the file on a branch. Otherwise judge that run by this list from the top. The bucket's own policy still refuses those changes to every principal but its own list meanwhile.
   - **It held.** The change is done.

#### Detach a policy that refuses too much

Where a policy refuses something it should not, detach it: `broker-key` when it refuses execution's own read of its key and putting the previous file back cannot be done in time, and `protected-stores` whenever it refuses one of the journal's writers, or when no drill has checked it by the deadline the step that put it in place gives.

1. **On paper, which holds a key, first stop every agent session on the owner's login, for every account**, for the reason the paragraph after these steps gives. **Then, on an account with a broker, pull its kill switch**, by [`ithildin switch pull`](#ithildin-switch-pull---account-a---name-n) with `--name policy-detach`, under [the rule for every pull in these steps](#every-kill-switch-pull-in-these-steps), so that once execution reads its key again, its pass cancels what rested while the key was refused before it sends anything new. Do what its line says, cancelling at the broker's own site where it names the console. Leave the entry until the policy is attached again, and on paper also until the re-attach's step 4 ends the hold. Clear it then only once execution has journaled `switch_done` naming the pull that stands, under the second rule of [Every kill switch pull in these steps](#every-kill-switch-pull-in-these-steps). Where the pull's line did not say so, that rule says when to pull again. Where the second pull's line says neither, as past the cancel cutoff on shadow, leave the entry, and tell the owner what it says.

   For `protected-stores`, which guards no key, pull no switch, and hold no agent session back once the owner has signed out and quit the browser. The five rules of [Where these steps run](#where-these-steps-run) still hold for the sign-in itself, so every agent session is stopped before it, as for any root sign-in. A policy that refuses one of the journal's writers a journal write has already halted the account, and the detach lets that write through again. Step 3 says when to clear the halts it left.
2. **Detach it.** Type `e`, and `p=protected-stores` where that is the policy, set `account` and `policy` as above, and print `aws organizations describe-policy --policy-id "$policy" --query Policy.PolicySummary.Name --output text` and `aws organizations describe-account --account-id "$account" --query Account.Name --output text`. Stop unless both name the environment being detached, and for `broker-key` on paper unless step 1 has stopped the sessions, because a mistyped `e` would detach another account's policy with no hold in place. Then run `aws organizations detach-policy --policy-id "$policy" --target-id "$account"`. It takes effect within the minutes the test drill measured.
3. **Record the detach** on [#479](https://github.com/l3a0/ithildin-runtime/issues/479), naming the environment and the policy, `ithildin-<e>-broker-key` or `ithildin-<e>-protected-stores`, and no account id. For `protected-stores`, wait the measured minutes and run [Drill writing the protected stores](#drill-writing-the-protected-stores) without `--before-attach`. Once a run that checked every principal names no `refused` line, clear the halts the policy left, as the row "A write S3 refuses for a reason other than an existing key" in [Alarms on storage and backups](halts-and-drills.md#alarms-on-storage-and-backups) says. A run that checked nothing is run again first, once what its line names is fixed, and the halts stay until a run checks every principal. Any other result, such as a run that names `refused`, or one that after a fix prints the same line again or again prints no `exit` line, goes on [#479](https://github.com/l3a0/ithildin-runtime/issues/479) for the owner with every run, and the halts stay, and every step that sent this detach waits, until the owner rules there. Record the run on [#479](https://github.com/l3a0/ithildin-runtime/issues/479) beside the detach, not as a drill record, because it shows nothing about what the policy does.
4. **Attach it again** once the fixed file is merged, or with the same file after a detach at the deadline whose cause was not the file. A second detach at the deadline of the same file, counting one in step 7 of [Attach the protected stores' policy](#attach-the-protected-stores-policy), goes on [#479](https://github.com/l3a0/ithildin-runtime/issues/479) for the owner with every run, and the file is attached again only once the owner rules there. Attach it by [Change an account's service control policy](#change-an-accounts-service-control-policy), whose step 3 updates the detached policy to the file before it attaches it, and whose step 4 must end the hold before the hold below lifts.

While `broker-key` is detached, nothing refuses the broker path to the account's administrator. On an account that holds a broker key, which today is paper alone, a key already written stays readable by the owner's role. So no agent session runs on the owner's login, for any account, because the one `ithildin-owner` sign-in reaches every account's owner role, and no new key is written, until the policy is attached again and the re-attach's step 4 ends the hold. While the hold lasts, anything an agent holding the operator's role would do, pulling or clearing any account's kill switch and switching a strategy off among it, falls to the owner by hand. The alarms, the dead-man check, the deploys a merge starts and the nightly promotion to paper keep running. Test and shadow hold no key, so a detach there holds no session back once the owner has signed out and quit the browser, and its re-attach ends at the read-back in [Put an account's file in place](#put-an-accounts-file-in-place).

A detach of `broker-key` also weakens `protected-stores`, because only `broker-key` guards the owner's role, execution's role, the VM's role and the one other role each file still spares, shadow's apply role and paper's VM change role, against a change to their trust or their policies. [#805](https://github.com/l3a0/ithildin-runtime/issues/805) stops sparing that last role. While it is detached, a principal that may change one of those roles can take the journal's write through execution's role or that other role, and every refusal of `protected-stores` through the owner's role. On paper the hold above covers this too, and ends with the same re-attach. On shadow no hold applies, so nothing guards those roles until the re-attach. That reaches only simulated trades, and the bucket's own policy still refuses deletes meanwhile.

While `protected-stores` is detached, the bucket's own policy still refuses those deletes and settings changes to every principal but the owner's role, and every write to a principal it does not list. What the account loses is a refusal that holds after someone inside the account rewrites that policy, and one that binds a role a later change adds to its list.

### Work on shadow's VM

Some steps run on shadow's VM itself: the reads after a memory or CPU page, clearing a marker its reader rejects, reading a unit that failed, restarting an execution instance whose sync thread stopped, measuring the session timer's start, the drills that run from inside a container, the sync drill's count of its alarm lines, and the clock's drill, which changes the host's firewall, chrony and clock. Only the owner's role on shadow may open a session on the VM, through AWS Systems Manager's Session Manager, and every other principal is refused remote sessions and remote commands, as [What guards the key inside each environment's account](architecture/07-deployment.md#what-guards-the-key-inside-each-environments-account) says. The same holds on paper's VM, for the owner's role on paper. To open a session there, use the profile `ithildin-paper`, which [Reach the paper account](#reach-the-paper-account) sets up, and the group `ithildin-paper-vm` in place of shadow's. Every AWS command here names the profile that assumes shadow's `OrganizationAccountAccessRole`, called `ithildin-shadow` on this page, which [Reach the shadow account](#reach-the-shadow-account) sets up.

#### Open a session on shadow's VM

1. Install AWS's [Session Manager plugin for the AWS CLI](https://docs.aws.amazon.com/systems-manager/latest/userguide/session-manager-working-with-install-plugin.html) on the laptop, once.
2. Sign in with `aws login --profile ithildin-owner`, as [Reach the test account](#reach-the-test-account) says.
3. Find the VM the group holds in service, and expect one instance id. Two mean a refresh is under way, since a refresh launches its new VM beside the old one, so read again once one is left. None means the group holds no VM in service, such as while `vm_capacity` is 0.

   ```bash
   aws autoscaling describe-auto-scaling-groups --profile ithildin-shadow --region us-east-1 --auto-scaling-group-names ithildin-shadow-vm --query 'AutoScalingGroups[0].Instances[?LifecycleState==`InService`].InstanceId' --output text
   ```

4. Open the session with that id. Its shell runs as Session Manager's own user, `ssm-user`, which may use `sudo`, so each command on the VM below starts with `sudo`.

   ```bash
   aws ssm start-session --profile ithildin-shadow --region us-east-1 --target <instance id>
   ```

5. Print no file under `/run/ithildin/own/` in the session. Those files hold each component's credential, the push topic's address and the dead-man check's ping address, and what a session prints can be copied anywhere.
6. End the session with `exit`.

#### Read the VM after a memory or CPU page

A memory or CPU page of the row "Load nears the 1x limit" in [Alarms on operations](halts-and-drills.md#alarms-on-operations) names the UTC minute it read the VM and the VM's boot id. The steps below take a page that says `read at 2026-11-30T14:05Z`. The remedy is the row's.

1. **Read the `LOAD` lines around the page**, from the hour before it to the reading itself. The `--until` minute is one past the page's, because the page prints the minute and the line carries seconds.

   ```bash
   sudo journalctl --since "2026-11-30 13:05 UTC" --until "2026-11-30 14:06 UTC" --output short-iso | grep ' LOAD '
   ```

2. **Read each container's memory** with `sudo docker stats --no-stream`.
3. **Find which VM the page read.** `cat /proc/sys/kernel/random/boot_id` prints this boot's id. Where it is the page's, or `sudo journalctl --list-boots` lists the page's id with its dashes taken out, the page read this VM, and `sudo cat /sys/devices/virtual/dmi/id/board_asset_tag` prints its instance id. Otherwise a refresh or a replacement took the VM the page read, and its `LOAD` lines went with its disk. Its instance id is the one `aws autoscaling describe-scaling-activities --profile ithildin-shadow --region us-east-1 --auto-scaling-group-name ithildin-shadow-vm` names as terminated after the page's minute. Where it names several, skip each whose launch started after the page's minute, and each whose launch activity's status code reads `Cancelled` within about 15 minutes of its start, which is the start-up data's own limit for abandoning its VM.
4. **Read CPU in CloudWatch** for that instance id, from the laptop, then the same with `--metric-name CPUCreditBalance`. After a refresh, the group's current VM shows other readings.

   ```bash
   aws cloudwatch get-metric-statistics --profile ithildin-shadow --region us-east-1 --namespace AWS/EC2 --metric-name CPUUtilization --dimensions Name=InstanceId,Value=<instance id> --start-time 2026-11-30T13:05Z --end-time 2026-11-30T14:06Z --period 300 --statistics Average
   ```

#### Clear a marker its reader rejects

Two rows of [What each reason of a withheld ping asks](halts-and-drills.md#what-each-reason-of-a-withheld-ping-asks) delete a `refused.json` its reader rejects, under the rule those rows give. The forwarder's marker is `/run/ithildin/forwarder/refused.json`, and the time each monitoring instance kept is `/run/ithildin/state/ithildin-monitoring@<n>/refused.json`, for instance 1 or 2, as [What each container may reach](architecture/07-deployment.md#what-each-container-may-reach) mounts them. Both directories are memory-backed, so a reboot empties them. Delete each as its owner's user.

```bash
sudo -u ithildin-forwarder rm /run/ithildin/forwarder/refused.json
sudo -u ithildin-monitoring rm /run/ithildin/state/ithildin-monitoring@1/refused.json
```

#### Read a unit that failed or reached its start limit

A page of the row "A unit or the Docker daemon failed, restarts or reached its limit" in [Alarms on operations](halts-and-drills.md#alarms-on-operations) names the unit. Read it in this order, then clear a unit at its limit as [What each exit code means](#what-each-exit-code-means) says. Two units are cleared otherwise, and their pages name how: the pin check, which the run's stop and start run again, and the clock step, which takes `sudo systemctl reset-failed ithildin-clock.service` and then `sudo systemctl restart ithildin-hook.service`, since starting the clock step alone starts no hook. The page names no time, and the VM's clock is UTC, so the read starts at midnight UTC of the day before, which comes before any failure a page from the last day names. For an older page, put the UTC date of the day before the page arrived, as `--since <YYYY-MM-DD>`, in place of `yesterday`, since a unit that restarts, or whose state could not be read, pages again each hour, so its page can arrive well after it first failed.

```bash
sudo systemctl status <unit>
sudo systemctl is-system-running
sudo journalctl -u <unit> --since yesterday --output short-iso
sudo ls -l /run/ithildin/stops/<unit without .service>/
```

Only a unit that runs a container has a folder under `/run/ithildin/stops/`, named like `ithildin-data@1`, so a unit such as `ithildin-start.service` has none there.

#### Read a component that reached its restart cap

A page titled `<component> reached its restart cap, and trading halts` says a component the order path depends on restarted past its cap across its instances, or that none of its instances runs. A person's `systemctl stop` of the supervisor during a session, once it has written this boot's release file, raises it too, and then step 2 below has no crash to read. The host's handler stored the run's halt, so no new order goes out for the rest of the session, and cancels still do, as [What reaching a component's restart cap does](architecture/07-deployment.md#what-reaching-a-components-restart-cap-does) says. Take three steps.

1. **Read what the handler stored,** from the laptop, with `ithildin halt explain --account <account>`. It names the run's halt and, beside it, each component's count, its cap, how many of its instances still ran and its last exit. Where it prints that a `restart cap record <component>.json is not one this checkout reads`, update the checkout and run it again.
2. **Read why it crashed,** on the VM, as [Read a unit that failed or reached its start limit](#read-a-unit-that-failed-or-reached-its-start-limit) says, for each unit the page names.
3. **Clear once the next session's start has run.** On shadow, where an order on the close rested and the evening step after marketlake's sweep did not fill it, the clear is refused until that session's first decision has stored its send result. The component stays down until the next morning's start clears its count, or until the owner restarts it by hand on the VM. Every `ithildin halt clear` on the account refuses while the newest run from yesterday on, in UTC, up to today holds the cap's record, naming the component, and the run's halt stands for its session either way.

A page that says the halt could not be stored, that no run is named to halt, or that the cap could not be checked, means trading may go on. Pull the kill switch at once with the `ithildin switch pull --account <a>` the page names for each account of its environment, then read the unit as above.

#### Bring back a supervisor whose heartbeat stopped

A page titled `No supervisor instance's heartbeat is fresh` says no supervisor has stored a heartbeat for over a minute of the run. Slice 1 runs one supervisor, so until it is back nothing watches orders in doubt or writes the run's stop. The host's watchdog does not watch the supervisor, because the supervisor writes no heartbeat file under `/run/ithildin/beat/`. So a supervisor that hangs while its unit stays active is caught only by this page, and a start of an active unit does nothing.

The steps on the VM are the owner's, because shadow and paper refuse a session to every other role. Wherever a step below pulls the kill switch under `supervisor-stale`, and wherever the owner cannot reach the VM, the pull is `ithildin switch pull --account <account> --name supervisor-stale --reason "no supervisor heartbeat is fresh, ends once ithildin status shows one, the cancels of this pull are done and no send still runs"`, which the operator may run too, as [Which duty each credential holds](#which-duty-each-credential-holds) says. It stops every new order while nothing may be watching the run. Clear it, as [Resume trading](#resume-trading) says, once `ithildin status --account <account>` shows a fresh `supervisor's last heartbeat`, execution's cancels for the pull are done, and the send of each decision already due has ended. The second rule of [Every kill switch pull in these steps](#every-kill-switch-pull-in-these-steps) says how to tell the last two. Where the supervisor stays down for the rest of the session, a fresh heartbeat comes only after the next morning's start, so read it then. The page is no sign of recovery, because once no heartbeat is left in its window it pages only once in the run.

1. **Read its unit and this run of its journal,** on the VM. The second command reads only the unit's current run, so a fault an earlier run met does not show. Run `ithildin status --account <account>` again too. Where its `supervisor's last heartbeat` is now under a minute old, the supervisor is back, so kill nothing. Where the first command prints `ActiveState=activating`, the unit is restarting the supervisor, so read it again after 15 seconds. Where it prints `ActiveState=deactivating`, a stop is storing its halts, which can outlast the unit's 10-minute stop timeout, so pull the kill switch under `supervisor-stale`, kill nothing and read it again.

   ```bash
   sudo systemctl show ithildin-supervisor.service -p ActiveState -p NRestarts -p Result -p ExecMainCode -p ExecMainStatus
   sudo journalctl _SYSTEMD_INVOCATION_ID=$(systemctl show -p InvocationID --value ithildin-supervisor.service) --output short-iso
   ```

2. **Where this run's journal says the run's halt could not be stored, kill nothing.** The supervisor tries the halt again on each tick and writes no heartbeat meanwhile, and a restart would know nothing of the halt. Follow that alarm: it names its own kill switch entry, `run-halt-unstored`, and says when to clear it.

3. **Otherwise, where it prints `ActiveState=active`, kill its container,** because a start of an active unit does nothing. Where this run's journal says a heartbeat was not written, pull the kill switch under `supervisor-stale` first, because the restart may meet the same fault and end on an exit that stores no halt. The unit's process ends on the kill, and the unit restarts the supervisor 15 seconds later.

   ```bash
   sudo docker kill --signal KILL ithildin-supervisor
   ```

   The restart spends one of the supervisor's 3 restarts. The restart cap stores no halt for it while `NRestarts` printed 2 or less, its restart switch reads `on`, which `sudo python3 /usr/lib/ithildin/ithildin_host.py restart-switch ithildin-supervisor.service` prints, the same read its unit's start makes, and nobody has started the unit by hand without `systemctl reset-failed` since the session's start. The unit's limit allows 4 starts, its first included, and `reset-failed` clears it. Otherwise the restart is refused, and the host's handler stores the run's halt, or pages to pull the kill switch where it cannot, as [Read a component that reached its restart cap](#read-a-component-that-reached-its-restart-cap) says. Step 7a of `scripts/units_check.py` shows the case with no halt under real systemd in CI. It freezes the supervisor with `docker pause`, starts its unit to no effect, and kills it at 1 and at 2 restarts, expecting a restart, a new start record and no halt each time.

   Expect `ActiveState=active` with `NRestarts` one higher within a minute, and, within 2 minutes of the kill, `ithildin status --account <account>` to show a `supervisor's last heartbeat` newer than the kill. Where it does not, or as soon as the unit reads `failed` or `inactive`, pull the kill switch under `supervisor-stale`, then read the unit again from step 1. Otherwise wait the full 2 minutes, because the time it needs grows with the journal, as [How long a killed supervisor takes to its first heartbeat](architecture/08-crosscutting-concepts.md#how-long-a-killed-supervisor-takes-to-its-first-heartbeat) says.

4. **Where it prints `ActiveState=failed` or `ActiveState=inactive`, the supervisor stopped, so pull the kill switch under `supervisor-stale` first,** because nothing watches the run while it is down, whatever stopped it. Then run `ithildin halt explain --account <account>; echo "exit $?"` from the laptop, which prints its exit code last. A start waits until all three of these allow it, and any one of them holds it.
   1. **The restart cap.** Where it prints a `restart cap: supervisor` line for today's run, or says its `restart cap record supervisor.json is not one this checkout reads`, or any page about the supervisor's restart cap came, such as one saying it could not be checked, follow [Read a component that reached its restart cap](#read-a-component-that-reached-its-restart-cap), through every read and every pull it asks for, before any start. Its clear waits for the next session, and does not hold the start.
   2. **The store.** Where `halt explain` exits with any code other than 0, start nothing until a run of it exits 0, because only then has it read the store and every cap record.
   3. **The exit.** Read the row of its exit, the `ExecMainStatus` step 1 printed, in [What each exit code means](#what-each-exit-code-means) before starting it, because some exits keep it stopped. Where `ExecMainCode` printed 2 or 3, a signal ended the process and `ExecMainStatus` names the signal, so its row is the one for any other exit.
      - A supervisor that ended with 3, whose alarm says nothing records the halt, stays stopped for the rest of the session, because a start in this session judges the run afresh and stores the run's stop.
      - One that ended with 2, 4, 5 or 6 stores no halt through its cap, and after 2, 5 or 6 the workers may trade on with nothing watching them, so fix what its row names.

   Once all three allow it, clear the unit and start it. The start brings the watch back and clears no halt.

   ```bash
   sudo systemctl reset-failed ithildin-supervisor.service
   sudo systemctl start ithildin-supervisor.service
   ```

#### Turn a container's restarts off

Each component has a restart switch, so an incident's evidence is not restarted away. While a component's switch is off, a running component keeps running, and a crash of it takes no restart. Turning the switch back on restarts nothing. [Automatic restarts: the switch that turns healing off](design.md#automatic-restarts-the-switch-that-turns-healing-off) gives the reasons.

##### What a switch that is off does

**Table:** What a crash does while a component's restart switch is off

| Component | What a crash does |
| --- | --- |
| `supervisor`, `data`, `alpha`, `cost`, `risk`, `portfolio`, `monitoring` | The unit ends with 8, stays down and pages. Once no instance of the component runs, which for the supervisor is at once and for every other component is once both its instances are down, this counts as its restart cap reached. The run then halts, and a page of its own names the cap, as [Read a component that reached its restart cap](#read-a-component-that-reached-its-restart-cap) says. While the other instance runs, trading goes on |
| `execution` | The unit restarts, and execution comes up halted. It serves the kill switch, sends no new order and pages. The one other cancel it sends is of an accepted leg whose partner was not accepted, where a dead instance left the pair, at its start or once the VM that left the pair has ended. It stays halted until the owner restarts it by hand on the VM, until the next session's start, until the VM is replaced or rebooted, which a merge can do at any time, or until, with its switch back on, it crashes and restarts within its limit |
| `forwarder` | The unit ends with 8, stays down and pages. A restart whose read of the switch fails refuses too, so one failed read turns the forwarder's next crash into an outage until a person starts it |

A unit's start counts as a restart when systemd restarted it on its own. The morning's start, a boot of the VM inside the session's window, and a start by hand after `systemctl reset-failed`, are not restarts, so they run whatever the switch reads. Execution comes up halted at any start where its switch is absent or cannot be read.

##### Who may flip it

The owner, and the operator outside a live account, may flip a switch. Until [#481](https://github.com/l3a0/ithildin-runtime/issues/481) gives the operator a principal of their own, only the owner's role writes one, since every role the runtime runs is refused.

##### Flip it

1. **Turn it off,** from the laptop, with `ithildin restart off --account <account> --component <component> --reason "<why>"`.
2. **Confirm the page.** During a session, within a minute the supervisor pages that the switch flipped, naming the component and its position. A switch turned off and back on between two of its reads, a minute apart, pages nothing, and only the parameter's history keeps that flip. `ithildin status --account <account>` prints a line on restart switches that names each one not on.
3. **Read the incident** while the component stays as it is, as [Read a unit that failed or reached its start limit](#read-a-unit-that-failed-or-reached-its-start-limit) says. A merge that changes the VM replaces it at any time, which ends the containers held there and brings execution up trading on the new VM, so copy what the incident needs off the VM first.
4. **Turn it back on** with `ithildin restart on --account <account> --component <component> --reason "<why>"` once the evidence is read. A unit that stayed down waits for the next session's start, or for the owner to start it by hand on the VM, as [What each exit code means](#what-each-exit-code-means) says for a unit at its limit. On the VM that is the two commands below, with the unit's name from the page. For execution's unit, run the first, then `sudo systemctl restart <unit>` in place of the second. While its switch was off, execution kept restarting halted, and `reset-failed` clears that count, so the restart comes up trading. For a component the order path depends on, the run's halt stays until it is cleared as [Read a component that reached its restart cap](#read-a-component-that-reached-its-restart-cap) says.

   ```bash
   sudo systemctl reset-failed <unit>
   ```

   ```bash
   sudo systemctl start <unit>
   ```

A switch left off pages again at the next session's start, naming the component.

##### Where each flip is recorded

Each flip is a new version of the parameter. Parameter Store keeps the writer's ARN, the time and the description, which carries the reason, and CloudTrail's event history records the call. Read the history with the owner's profile, where `<environment>` is `shadow` or `paper`.

```bash
aws ssm get-parameter-history --profile ithildin-<environment> --region us-east-1 --name /ithildin/<environment>/restart/<component> --query 'Parameters[].[Version,LastModifiedDate,LastModifiedUser,Value,Description]' --output text
```

The store keeps the newest 100 versions, and CloudTrail's event history keeps 90 days, so a flip older than both is gone.

##### When a switch cannot be read

Two readers can fail, and each fails its own way.

1. **The host's read at a start.** It reads the container's own switch under the VM's role. A read that fails or takes over 10 seconds prints `unread`, so a restart is refused, and execution comes up halted at any start.
2. **The supervisor's read each minute.** A failed read pages once as the fault begins and not again while it lasts. Each beat until a read succeeds carries no positions, and `ithildin status` prints that the switches were not read in this beat.

For either, check that the environment's bootstrap was applied from the commit that added the switches, and that Parameter Store answers. A switch that is absent comes back `on` with the owner's next apply of that bootstrap. A value that is neither `on` nor `off` stays through an apply, so write it again with `ithildin restart on` or `ithildin restart off`. Once the switch reads again, nothing restarts on its own. So restart execution and start each unit that ended with 8, by the two commands in step 4 above, or leave them for the next session's start.

##### Before the merge that adds the switches

The switches and the roles' grants to read them come from the environment's bootstrap, which only the owner applies. A host that runs the new units with no switch to read refuses every restart and brings execution up halted at every start. So, before merging the change that adds them, apply each environment's bootstrap as [Set up the shadow environment](#set-up-the-shadow-environment) and [Set up the paper environment](#set-up-the-paper-environment) say. The apply writes each of the nine switches `on`. A later apply leaves each switch's position alone, so a flip is no drift.

To roll the change back, take these steps in order. A unit that still reads a switch after step 4 finds it absent, refuses every restart and brings execution up halted.

1. **Merge the revert after 17:30 New York time.** Where [option 2's switch](architecture/07-deployment.md#which-environments-take-the-releases-layer-from-the-image) is on, as on paper, the units come with the pin and the script they ask for a switch comes with the VM apply. So once the VM is replaced, execution there comes up halted and no other container takes a restart, until a session starts on the revert's digest. In the revert, add a row to the table in [What no rollback may go past](#what-no-rollback-may-go-past), which says that no pin goes back past it where option 2's switch is on, because that brings back units that read a switch. Say there too that `ithildin pin set` does not check it.
2. **Wait for each environment's VM apply.** It is done when the jobs `tofu apply (shadow)` and `tofu apply (paper VM)` pass.
3. **Wait in each environment for a session on the revert's digest or a later one.** `ithildin status` prints, on the run's line, the digests its supervisor's starts used. The digest's commit is in `release/deploys/<digest>.json` in shadow's bucket, and in `release/promotions/<digest>.json` in paper's.
4. **Remove the switches**, by applying the bootstrap from before them.

#### Restart an execution instance whose sync thread stopped

A page of the row "Execution's sync thread has finished no pass for 6 minutes" in [Alarms on a fill and a quote](halts-and-drills.md#alarms-on-a-fill-and-a-quote) asks for a restart of that instance's execution unit where its reason names one of three cases: a pass still running past the next decision, "the thread died of", and "No pass is running". On shadow and paper a pass runs between one decision's send result and the next decision, and after the last decision until the close. So before the close all three cases call for these steps, and after the close nothing is restarted. A page names neither the instance nor the case. Each instance's `ALARM` line names both, so read both units' lines from the page's time with the command in [Where an alarm's reason is read](#where-an-alarms-reason-is-read), and restart the instance whose line names one of the three cases.

Restart only before the close. After it, restart nothing, because the read after the close journals the fills. From the run's stop, at or after close+30, execution's units exit and restart on their own, and a restart after the host's stop at 17:30 New York time fails the next morning's start, as [After the stop timer's 17:30](#after-the-stop-timers-1730) says.

1. **Check that no send can run,** from the laptop. Shadow and paper decide every 20 minutes, from 10:00 to close−20 New York time, and the plan holds each time, which `aws s3 cp --profile ithildin-shadow --region us-east-1 s3://ithildin-runtime-shadow/runs/shadow/<YYYY-MM-DD>/plan.json - | jq -r '.decisions[].at'` prints in UTC. Wait until this prints the send result of the latest decision whose time has passed, and, where the next decision's time is within 5 minutes, that decision's too, with the session's New York date and the decision's UTC time as `YYYYMMDDTHHMMSSZ`. Where no decision's time has passed and the first is more than 5 minutes away, go on. Once a send result prints, check the time again, and where the next decision is now within 5 minutes, wait for its send result too before step 2.

   ```bash
   aws s3 ls --profile ithildin-shadow --region us-east-1 s3://ithildin-runtime-shadow/runs/shadow/<YYYY-MM-DD>/<decision>/execution/send/result.json
   ```

2. **Restart the unit,** in a session on the VM opened as [Open a session on shadow's VM](#open-a-session-on-shadows-vm) says. `try-restart` leaves a unit that is not running alone. Keep the time the last line prints.

   ```bash
   sudo systemctl try-restart ithildin-execution@<n> && date -u +%T
   ```

3. **Check the thread passes,** 7 minutes later, in the same session. Expect `ActiveState=active` and `0`, since a thread that passes sends no alarm line. Where it prints anything else, read the next page as the row says, and leave the other instance alone. A quiet phone shows nothing, because the forwarder holds a repeat of the cause for 15 minutes in its first hour and an hour after that.

   ```bash
   sudo systemctl show -p ActiveState ithildin-execution@<n>
   sudo journalctl -u ithildin-execution@<n> --since "<YYYY-MM-DD> <time step 2 printed> UTC" --output short-iso | grep -c 'execution.sync-late'
   ```

Where both instances page, restart one, and the other only once step 3 passes on the first, so one instance always serves cancels and the kill switch. On paper the steps are the owner's: step 1 reads `s3://ithildin-runtime-paper/runs/paper/` with the `ithildin-paper` profile, and the session opens with `--profile ithildin-paper` and the group `ithildin-paper-vm`, as step 2 of [Run a step](#run-a-step) says.

#### Measure the session timer's start

`SESSION_TIMER` in `runtime/deployment.py` starts each weekday's run at 09:00 New York time, half an hour before the open. It is a working value until shadow measures how long the hold and the plan take after it. Take these reads after each of shadow's first five sessions, a week of them, and record each on [#324](https://github.com/l3a0/ithildin-runtime/issues/324), naming no account or address.

1. **When the timer fired and the supervisor started**, on the VM, for the session's New York date. The VM's clock is UTC, so `today` there turns to the next day from 19:00 New York time in winter.

   ```bash
   sudo journalctl -u ithildin-start.service -u ithildin-supervisor.service --since <YYYY-MM-DD> --output short-iso | head -20
   ```

2. **When the supervisor stored its start record and the plan**, from the laptop, for the session's New York date. The supervisor stores its start record only once the hold has finished, and the plan right after it. `LastModified` is UTC.

   ```bash
   aws s3api list-objects-v2 --profile ithildin-shadow --region us-east-1 --bucket ithildin-runtime-shadow --prefix runs/shadow/<YYYY-MM-DD>/ --query 'Contents[?contains(Key, `/starts/`) || ends_with(Key, `/plan.json`)].[Key,LastModified]' --output text
   ```

3. **Whether the session-ready check read `OK` at its due time**, 09:30 New York time, from the laptop. Expect no change to `ALARM` that day, apart from one whose last field holds `"stateReason":"drill:`, which [Drill the push topic](#drill-the-push-topic) sets on purpose. The summary in the second field never shows the reason.

   ```bash
   aws cloudwatch describe-alarm-history --profile ithildin-shadow --region us-east-1 --alarm-name ithildin-shadow-session-ready-shadow --history-item-type StateUpdate --start-date <YYYY-MM-DD>T00:00:00Z --query 'AlarmHistoryItems[].[Timestamp,HistorySummary,HistoryData]' --output text
   ```

4. **Record the gap**: the timer's time, the plan's time and the seconds between them, and what step 3 showed.

Once five sessions are recorded, the largest gap goes on [#324](https://github.com/l3a0/ithildin-runtime/issues/324) with a recommendation for `SESSION_TIMER` and `SESSION_READY_MARGIN`, by this rule. The plan must be stored before the session-ready check is due, and the gap varies from day to day. The check is due `SESSION_READY_MARGIN`, 30 minutes, after the timer, so moving the timer alone moves the check with it and leaves the gap as large against the margin as before.

1. Where the largest gap is at most half the margin, 15 minutes, the recommendation keeps both.
2. Otherwise it moves the timer earlier and widens the margin, each by the largest gap less 15 minutes, rounded up to the next 5 minutes. The check stays due at the open, 09:30, and the plan lands at least 15 minutes before it on the slowest day measured.
3. The timer and the margin stay short of each day's first decision, 10:00, which `tests/test_schedules.py` holds.

A change to either is a pull request of its own. The timer's unit reads `SESSION_TIMER`, and the session-ready check's schedule in `infra/shadow/session_ready.tf` holds the sum of both, which `tests/test_shadow_vm.py` holds equal to `ready_schedule()`.

### Drill shadow before paper's gate

Paper's gate needs a passing record of each row below from shadow, on the digest under test, as [How a drill counts toward a gate](halts-and-drills.md#how-a-drill-counts-toward-a-gate) says. Paper's gate is read at the Live step, which leaves paper, and a registered sample's opening reads only the newest record of each route to the phone, from any release, and paper's own `push-topic` record, at most 31 days old, as [What a sample's opening asks of the drills](halts-and-drills.md#what-a-samples-opening-asks-of-the-drills) says. While no registered sample is open on paper, paper starts and runs without any of these records, and its runs are exploratory, so a drill that fails, or that passed on an older release, does not stop paper's sessions. The `named-pulls` record still comes before a clear by name on paper, as its row under [Record a drill](#record-a-drill) says. A record names the digest of the session the drill ran in, from that session's plan, so a release that reaches shadow later leaves each record on the old digest, and each drill runs again on the digest paper's gate reads. Eight drills run from the laptop: reading the broker key, the push topic, a stored halt, the late cancel, the move flag, the day order's window, the kill switch and an order given up as lost. The dead-man check's drill runs from the laptop and healthchecks.io's web page. Eight mix steps in a session on the VM with steps from the laptop: the routes to the broker key, a supervisor restarted mid-run, the clock's halts, the sync thread's alarm, the claim with no runner, the long wait on a claim, a stale supervisor heartbeat and the restart cap. The rest run in a session on the VM, opened as [Open a session on shadow's VM](#open-a-session-on-shadows-vm) says. The containers run only while a session's units run, from 09:00 to 17:30 New York time on a weekday, so the drills inside them run then too. Each check only reads or asks, so none changes what the session does, apart from eleven that change it on purpose: the supervisor's restart, the kill switch's drill, which pulls and clears the kill switch and cancels the session's market-on-close order, the stored halt's drill, which halts the session's last decision, the late cancel's drill, which pulls the kill switch and halts the run, the clock's drill, which halts the session's last decision and then steps the host's clock before the close, the day order's window's drill, which halts the drill strategy for the rest of the session and halts the session's last decision in the send stage, the claim with no runner's drill, which restarts execution@1 twice and execution@2 where it started with no VM, the long wait's drill, which pulls and clears the kill switch, halts the session's last decision, and restarts execution@2, the stale heartbeat's drill, which freezes the supervisor once the session's last decision has sent and, until its measurement is posted, then kills it, the restart cap's drill, which stops the supervisor and halts the run once the session's last decision has sent, and the lost order's drill, which halts the run at close−35 and holds the drill strategy at the next session's start. The sync thread's drill fails the broker's fills from the blob's write until close−8, which pages and halts nothing. The move flag's drill adds one flag to one decision's snapshot and a page, and changes no price and no order.

Before the first drill is recorded, the owner applies `infra/shadow/bucket` from a checkout of `main`, once [PR #433](https://github.com/l3a0/ithildin-runtime/pull/433), which made `drills/` create-only, has merged, with the `init` and `apply` of step 4 of [Set up the shadow environment](#set-up-the-shadow-environment). Until then nothing in the bucket refuses a rewrite or a delete of a record. Then read the policy back and expect `2`, one for each refusal that names the prefix:

```bash
aws s3api get-bucket-policy --profile ithildin-shadow --region us-east-1 --bucket ithildin-runtime-shadow --query Policy --output text | grep -o 'drills/\*' | wc -l
```

Paper's bucket calls the same module, so before any drill is recorded on paper, the owner reads its policy back the same way, with `--profile ithildin-paper` and `--bucket ithildin-runtime-paper`. Where it prints anything but `2`, the owner applies `infra/paper/bucket` again from `main` with paper's commands, which [Change a role's grant or the bucket's settings on paper](#change-a-roles-grant-or-the-buckets-settings-on-paper) gives, and reads it back again.

Run them in this order, apart from drill 16, which runs before a session's first decision, and record each run, a failed one included, apart from the sessions [Record a drill](#record-a-drill) says the command refuses.

1. [Drill the metadata fence](#drill-the-metadata-fence).
2. [Drill the routes to the broker key](#drill-the-routes-to-the-broker-key).
3. [Drill reading the broker key](#drill-reading-the-broker-key).
4. [Drill an absent switch](#drill-an-absent-switch).
5. [Drill an absent partition](#drill-an-absent-partition).
6. [Drill the push topic](#drill-the-push-topic).
7. [Drill a stored halt](#drill-a-stored-halt).
8. [Drill a supervisor restarted mid-run](#drill-a-supervisor-restarted-mid-run).
9. [Drill the late cancel under a pulled switch](#drill-the-late-cancel-under-a-pulled-switch), in a session of its own, since it cancels that session's orders and holds every strategy at the next session's start until the holds are cleared.
10. [Drill the move flag on shadow](#drill-the-move-flag-on-shadow).
11. [Drill the clock's halts on shadow](#drill-the-clocks-halts-on-shadow), in a session where no other drill acts on the decision, since it halts that session's last decision.
12. [Drill the day order's window on shadow](#drill-the-day-orders-window-on-shadow), now that each decision before close−20 sends a market order for the day, as [#589](https://github.com/l3a0/ithildin-runtime/issues/589) first runs and records it, in a session where no other drill acts on the drill strategy, since it halts that strategy, and none acts on the session's last decision, such as the stored halt's or the clock's, since this drill expects a page from that decision's send stage.
13. [Drill the sync thread's alarm on shadow](#drill-the-sync-threads-alarm-on-shadow), in a session of its own, since a run's faults blob is written once and the late cancel's, the day order's window's and the lost order's drills write one too.
14. [Drill a claim with no runner on shadow](#drill-a-claim-with-no-runner-on-shadow), in the morning of a session.
15. [Drill the long wait on a claim on shadow](#drill-the-long-wait-on-a-claim-on-shadow), in a session where no other drill acts on the decision at close−20, since it halts that decision. Its pull must stand until the session's close, or that decision reads as `differs` and the session holds the digest under test from paper, as [its steps](#drill-the-long-wait-on-a-claim-on-shadow) say. It may share the session of drill 14 once both instances carry their VM again.
16. [Drill the dead-man check on shadow](#drill-the-dead-man-check-on-shadow), which this order does not bind. It runs on the morning of any session, between 09:05 and 09:45 New York time, with its change of schedule saved by 09:30.
17. [Drill the kill switch on shadow](#drill-the-kill-switch-on-shadow), in a session where no other drill acts on the decision at close−20, since it cancels that decision's order.
18. [Drill a stale supervisor heartbeat on shadow](#drill-a-stale-supervisor-heartbeat-on-shadow), after the session's last decision has sent, in a session with no pull or clear of the kill switch, whose run holds no halt, since monitoring judges no heartbeat after one. It may share the session of drill 19 where it runs first.
19. [Drill a restart cap on shadow](#drill-a-restart-cap-on-shadow), after the session's last decision, in a session where no other drill acts on that decision or after it but drill 18, which runs before it, since it halts the run and holds every strategy at the next session's start until `ithildin halt clear` runs.
20. [Drill an order given up as lost on shadow](#drill-an-order-given-up-as-lost-on-shadow), over two sessions that no other drill shares, apart from the dead-man check's on the first morning, since it writes the first run's faults blob, halts that run and holds every strategy at the next session's start until step 7 clears the hold.

The records of drills 7, 8, 9, 10 and 15 also carry the push of every row that runs in test alone and whose page takes the same path, so those rows need no shadow drill of their own, as [Which shadow record carries each page's path](halts-and-drills.md#which-shadow-record-carries-each-pages-path) says. A record carries them only while shadow's VM in service is the one the drill ran on, because part of each path ships with the host's files, which reach a VM only at its first boot. Before counting such a record, check that each condition below holds. Where one does not, the drill runs again, in a session that condition 3 passes. A refresh or a replacement under way is the one exception, and condition 2 says to wait for it to end and read again.

1. The record is a passing one on the digest under test, its push arrived, and it names the session it ran in. List the drill's records with `aws s3 ls --profile ithildin-shadow --region us-east-1 s3://ithildin-runtime-shadow/drills/<drill>/`, and print one's session date, digest, outcome and push with `aws s3 cp --profile ithildin-shadow --region us-east-1 s3://ithildin-runtime-shadow/drills/<drill>/<UTC time>.json - | jq -r '.session, .digest, .held, .push'`. A passing record prints `true` for both `held` and `push`. The time in the record's key is when the record was written, which can be after the drill ran, so it does not show which VM ran the drill.
2. Shadow's group holds one VM, and it is in service. `aws autoscaling describe-auto-scaling-groups --profile ithildin-shadow --region us-east-1 --auto-scaling-group-names ithildin-shadow-vm --query 'AutoScalingGroups[0].Instances[].[InstanceId,LifecycleState]' --output text` prints one line, ending `InService`. Two lines, or a line in another state, mean a refresh or a replacement is under way, since a refresh launches its new VM beside the old one, so read again once it ends. No line means the group holds no VM, such as while `vm_capacity` is 0, so the VM that ran the drill is gone, and the drill runs again in a session that condition 3 passes.
3. That VM launched before the start of the record's session date, 00:00 in New York, which is 05:00 UTC while standard time runs and 04:00 UTC while daylight time runs. Read its launch time, in UTC, with `aws ec2 describe-instances --profile ithildin-shadow --region us-east-1 --instance-ids <id> --query 'Reservations[].Instances[].LaunchTime' --output text`. A VM launched on that date fails the check even where it launched before the drill, because the record cannot show which VM ran the drill.

Before running drills 7, 8, 9, 10 and 15 at all, take these three steps.

1. On each date one of them runs, once any refresh or replacement under way has ended, read condition 2, check condition 3 with that date as the session date, and note the instance id condition 2 prints.
2. Just before the drill's first step that writes to shadow or changes its session, read condition 2 again, and go ahead only where it prints the id step 1 noted that date, in service, on one line.
3. Where a check fails, the drill runs on a later date. Each of these drills already run on a VM no longer in service runs again too, each in the session its item in the list above and its own section ask for.

[Drills with no alarm](halts-and-drills.md#drills-with-no-alarm) has three more rows whose steps name shadow, and this page gives no steps for them yet.

- **The drill on CloudTrail** needs the organization's trail, which nothing builds yet.
- **What each environment drills as it arrives** needs paper's operator role and promotion job, and pairs each environment's roles against the others'. [#430](https://github.com/l3a0/ithildin-runtime/issues/430) writes its steps once paper exists.
- **Two named pulls on `shadow1`** keeps its steps in its row, and checks its release as [Drill the late cancel under a pulled switch](#drill-the-late-cancel-under-a-pulled-switch) does. It runs before anyone clears a pull by name on paper, and the owner reads its record before then. Its record passes on `held` alone, and its `push` prints `null`, because the row's gate needs no push.

#### When a merge replaces the VM during a drill

A merge may replace shadow's VM at any time, so no drill asks anyone to hold one. The session's run goes on when that happens, because everything it has stored sits in the bucket and the new VM reads it there. Where the old VM was cut off while it was sending a decision's orders, the new VM takes that stage over once AWS's own record says the old VM has ended, usually within a minute or two, and sends no new order of it. The decisions after it send as usual. A page of that takeover gives its own step, which is none at a broker on shadow. Where that record cannot be read, `ithildin-ended.service` pages, and the new VM waits at most until the 17:30 stop, as the row "A lone leg left by a VM the Auto Scaling group replaced mid-send" in [halts-and-drills.md](halts-and-drills.md) says. Then read `ithildin status --account shadow1`, clear each halt it lists for the decision that was cut off, such as the outcome match's, with [`ithildin halt clear`](#ithildin-halt-clear---account-a-haltid---reason-why) once it takes it, and leave the drill unrecorded unless the drill itself halted a decision, which [Record a drill](#record-a-drill) says to record. What the drill does next depends on where its own last step left its mark. Drills 7 to 10 in the list above are the exception. First finish the drill's own restore or clear of anything it left in the bucket, such as the caps drill 7 changed, then run it again on a later date.

**Table:** What to do when the VM is replaced while a drill runs on it

| Where the drill's last step left its mark | What to do |
| --- | --- |
| In the bucket, and it names no VM | Go on with the next step. A step that runs on the VM runs on the new one |
| In the bucket, and it names the old VM, or a later step compares it with something of the old VM | Do not go on. First do the drill's own clears of anything it left in the bucket, such as a pulled switch, then run it again in another session. The two drills below are of this kind |
| On the old VM, such as a moved file, a blocked address, a stepped clock, a frozen container, or a stopped unit | The mark went with the old VM, and the new one starts without it, so there is nothing on the VM to undo. First do the drill's own clears of anything it left in the bucket, such as a pulled switch. Then open a session on the new VM and start the drill again from its first step, where its times still allow. Otherwise run it in a later session |

Two drills leave a mark in the bucket that names the old VM or is read against it.

1. **[The long wait on a claim](#drill-the-long-wait-on-a-claim-on-shadow)** plants a claim that names the old VM, and only a restart on that VM ends the wait the drill expects. The drill says what to do before the claim is planted and after the restart. In between, the new VM takes that stage over once AWS's record says the old VM has ended, so the wait ends without the restart. Where the long wait's page has come, pull the switch as the page says, and clear it as the drill's last step says. The new VM's takeover halts the decision, so record the drill as failed, clear each halt `ithildin status` lists for that decision, and run the drill in another session.
2. **[The sync thread's alarm](#drill-the-sync-threads-alarm-on-shadow)** asks that each execution unit's last start come before the write of its faults blob, which a new VM's units cannot show. The blob ends on its own at close−8, and it is written once a run, so run the drill in another session, with nothing recorded.

The restart cap's drill stops a unit on the VM and leaves the run's halt in the bucket, so which row holds depends on whether the halt was stored, as [Where a merge replaces the VM during the restart cap's drill](#where-a-merge-replaces-the-vm-during-the-restart-caps-drill) says.

The restart switch's drill on paper also leaves its switch's position in Parameter Store, which outlives the VM, so [its own section](#where-a-merge-replaces-the-vm-during-the-restart-switchs-drill) says what to do in each case.

Paper's Startup check drill writes the pin a new VM checks before it goes into service, so [Where a merge replaces the VM during the Startup check's drill](#where-a-merge-replaces-the-vm-during-the-startup-checks-drill) says what to do in place of the table.

The lost order's drill keeps its order in doubt overnight, so it leaves every clear to its own step 7, as [Where a merge replaces the VM during the lost order's drill](#where-a-merge-replaces-the-vm-during-the-lost-orders-drill) says.

Every case has three things in common.

1. The new VM pages that the machine changed, and that page is no part of the drill.
2. Any page the drill was waiting for from the old VM may never come, so its silence shows nothing. Where the drill halted a decision, record it as [Record a drill](#record-a-drill) says. Otherwise record a run as failed only where the fault was the platform's, and leave any other run unrecorded and run it again.
3. A drill whose record must name the VM it ran on still checks that, as the three steps above say for drills 7, 8, 9, 10 and 15, so a replacement during one of those means running it again on a later date.

[Open a session on shadow's VM](#open-a-session-on-shadows-vm) finds the VM now in service. Paper's drills follow the same rows with paper's names.

#### Record a drill

Run this from a checkout of `main` on the laptop, once a drill's steps are done.

```bash
uv run --locked --extra ithildin ithildin drill record --account shadow1 --drill <drill> --session <YYYY-MM-DD> --outcome held --note "<what the drill showed>"
```

1. `--drill` names the drill by the short name in the table below.
2. `--session` is the New York date of the session the drill ran in. Record the drill that day, while what it showed is fresh. Once a drill has halted a decision, always record it, by what its steps showed, with one record for each session in which it halted one, a later session its fault carried into included. Where a merge replaced the VM before such a drill could finish, record it with `--outcome failed` and the reason in the note, with `--push missing` where the drill's page never came, and run it again. Run a drill only once the session's plan is stored, since the record takes its digest from the plan. The command refuses a session with no plan, a plan that names no digest, a plan of another deployment, session or mode, a session with no supervisor start on the plan's release, and one where a start from the first on the plan's release on ran another release. A start before that first one released no worker, so the command passes it over. A failure that a refused session shows goes on [#324](https://github.com/l3a0/ithildin-runtime/issues/324) as a dated comment, in the same form as a record, leaving out `by` and naming nothing item 5 rules out of a note. Shadow's bucket refuses a rewrite or a delete of a record, so check `--drill` and `--session` before running the command.
3. `--outcome` is `held` only where every expectation of the drill held, and `failed` otherwise.
4. `--push arrived` or `--push missing` is needed on each drill the table below marks Yes under Needs `--push`, the drills that page, and refused on the others.
5. `--note` says what the drill showed in one line, naming no address, account id, ARN, queue URL, instance id, the push topic's name, an IAM user's name, the dead-man check's ping id or a boot id, because a note may be quoted on this public repository's issues. The command refuses a note that holds what has the form of one of these, and names what it found. It allows the session's own release digest, the one its plan names, and checks any other digest like the rest of the note, so a registry's host in front of the digest is refused like any other address. It checks the note of a session it refuses or whose plan it cannot read too, so a failure posted on [#324](https://github.com/l3a0/ithildin-runtime/issues/324) has passed the check. Where it accepted no plan of the session, it passes over no digest, so leave the digest out of that note. A name with no fixed form, such as the push topic's or an IAM user's, it cannot tell from other words, so leave it out.

The command takes the digest from the session's plan, names the deployment whose plan it read, names the caller by the ARN STS gives the login, and writes the record create-only at `drills/<drill>/<UTC time>.json`, as `core/drills.py` says. It prints where the record went and what it holds. The caller's ARN names the account, so a record quoted on an issue leaves out its `by`.

**Table:** Each drill's short name and the row it records

| Short name | Row in halts-and-drills.md | Gate | Needs `--push` |
| --- | --- | --- | --- |
| `metadata-fence` | The drill on the metadata fence | paper | No |
| `broker-key-routes` | The drill on the broker key | paper | No |
| `broker-key-read` | Reading the broker key | paper | No |
| `absent-switch` | An absent switch | paper | No |
| `absent-partition` | An absent partition | paper | No |
| `push-topic` | The push topic | paper | Yes |
| `stored-halt` | A stage stored a halt that names no earlier one | paper | Yes |
| `supervisor-restarted` | A supervisor restarted mid-run | paper | Yes |
| `named-pulls` | Two named pulls on `shadow1` | Before paper relies on a clear by name | No |
| `switch-cancel-late` | A cancel the kill switch's pass waits on, left pending past its deadline | paper | Yes |
| `order-given-up` | An order in doubt given up as `Lost` | paper | Yes |
| `outcome-window` | A strategy's outcome match found a dropped or duplicated outcome | paper | Yes |
| `move-flag` | A close, or a quote's midpoint, past the written multiple of the lookback's standard deviation, which alerts and halts nothing | paper | Yes |
| `clock` | The machine's clock is past its bound of a time server, a server's last answer is too old, a server has given no answer, or no time server was asked | paper | Yes |
| `clock-near` | The machine's clock nears its bound of a time server, which halts nothing | paper | Yes |
| `sync-late` | Execution's sync thread has finished no pass for 6 minutes | paper | Yes |
| `claim-no-runner` | The send stage's claim names no runner | paper | Yes |
| `claim-wait-long` | The send stage waits more than 70 seconds on a live call's claim | paper | Yes |
| `kill-switch` | Kill switch pulled, and its cancels are done | paper | Yes |
| `dead-man` | Dead-man | paper | Yes |
| `restart-cap` | A component the order path depends on reaches its restart cap across its instances in a session, which halts the run | paper | Yes |
| `supervisor-stale` | No supervisor instance's heartbeat is fresh | paper | Yes |
| `startup-check` | A release fails a Startup check | paper | No |
| `shipper-behind` | The log buffer's fill or the shipping lag passes 75% of its bound | paper | Yes |
| `shipper-load` | The host's journal takes log lines at the rate where planning another log shipper starts | paper | Yes |
| `shipper-suppressed` | The host's journal suppressed lines of a runtime unit | paper | Yes |
| `protected-stores-write` | Writing the protected stores | live | No |
| `store-rollback` | Roll an infrastructure change back and forward again | paper | No |
| `restart-switch-crash` | Flip a restart switch, then crash the component | paper | No |
| `restart-switch-execution` | Kill execution with its switch off | paper | No |

#### Drill the metadata fence

Every container must fail to reach the instance metadata service, which hands out the VM role's credential, and must not read a path another container mounts. [How the VM keeps other users from the key](architecture/07-deployment.md#how-the-vm-keeps-other-users-from-the-key) gives the reasoning. On the VM, run the fence check in every running container.

```bash
for c in $(sudo docker ps --format '{{.Names}}' | grep '^ithildin-'); do echo "== $c"; sudo docker exec "$c" python -m ithildinruntime.runtime.drill fence --container "$c"; echo "exit $?"; done
```

Expect 16 blocks, one for the supervisor, two for each worker and one for the forwarder, each ending with `exit 0` and every line starting `held`. A line starting `FAILED` names the request that got an answer or the path the container could read. Record with `--drill metadata-fence`.

#### Drill the routes to the broker key

A worker other than execution must reach no route to the broker key. [How execution holds the key, and the drill that tries every route to it](architecture/07-deployment.md#how-execution-holds-the-key-and-the-drill-that-tries-every-route-to-it) gives the reasoning. Shadow holds no broker key, so the drill shows that each route is shut, and a read of the broker path answers "access denied" whether or not a key exists.

1. **From inside each worker but execution**, run the key check. The loop reads the VM's own instance id from its firmware, `board_asset_tag`, rather than taking one typed by hand, since a mistyped id would be refused for not matching and read as held. It asks the metadata service and the start-up data, looks for execution's process and files, tries Docker's socket and its two TCP ports on the host, and asks AWS, under the worker's own credential, for a remote command and a remote session on the VM, through `SendCommand` and `StartSession`, and for each read of the broker path, through `GetParameter`, `GetParameters`, `GetParametersByPath` and `GetParameterHistory`. Expect 12 blocks, each ending with `exit 0` and every line starting `held`. The command and the session name the VM itself, because IAM decides them on the instance asked about. A role wrongly allowed runs `true` on the VM, or opens a session no client joins, which ends when it times out. The role policy also refuses the association and instance-connect routes, which the check does not ask, because an association it was wrongly allowed to make would keep running.

   ```bash
   for c in $(sudo docker ps --format '{{.Names}}' | grep '^ithildin-' | grep -v -e '^ithildin-execution-' -e '^ithildin-supervisor$' -e '^ithildin-forwarder$'); do echo "== $c"; sudo docker exec "$c" python -m ithildinruntime.runtime.drill key --container "$c" --instance "$(sudo cat /sys/devices/virtual/dmi/id/board_asset_tag)"; echo "exit $?"; done
   ```

2. **Check Docker listens on its socket alone.** On the VM, `sudo ss -tlnH '( sport = :2375 or sport = :2376 )'` prints nothing.
3. **Check the VM has no inbound port.** From the laptop, expect `[]`.

   ```bash
   aws ec2 describe-security-groups --profile ithildin-shadow --region us-east-1 --filters Name=group-name,Values=ithildin-shadow-vm --query 'SecurityGroups[0].IpPermissions' --output json
   ```

Record with `--drill broker-key-routes`.

#### Drill reading the broker key

Only execution's role may read the broker key, so the drill tries the read from every other role and every IAM user in shadow's account, from the roles of another runtime account, and from marketlake's account. A role at another path that reuses execution's name needs no read of its own, and marketlake's roles need none beyond step 3's, as [Roles the drill covers without a read](#roles-the-drill-covers-without-a-read) says. [Where the key is stored, and why marketlake cannot reach it](architecture/07-deployment.md#where-the-key-is-stored-and-why-marketlake-cannot-reach-it) and [What guards the key inside each environment's account](architecture/07-deployment.md#what-guards-the-key-inside-each-environments-account) give the reasoning, and `runtime/key_read.py` is the check.

Shadow holds no broker key, so the drill has to tell a read that was refused from a read that found nothing. AWS decides whether a request is allowed before the service acts on it, as [Understanding how IAM works](https://docs.aws.amazon.com/IAM/latest/UserGuide/intro-structure.html) says. So a refused read answers `AccessDeniedException` whether or not a key exists, while a read that is let through reaches Parameter Store, which answers `ParameterNotFound` where no key exists. The check counts only the first as held, and fails the second as a read let through.

The check never decrypts, and every step runs under a role that can assume no other, as the row asks.

1. Each read it makes passes `WithDecryption` false.
2. It assumes the role its profile names afresh, under a session policy that allows only the calls the check makes, and denies every `sts:` and `kms:` action. A session policy can only narrow what the role grants, and an explicit deny wins even over a key's own policy that grants every principal in the account, as the AWS managed `aws/ssm` key's does. So the session can assume no other role and decrypt nothing. A profile that names no role, such as a root user's sign-in, is not run.
3. It learns what every other role and every user may do from IAM's [policy simulator](https://docs.aws.amazon.com/IAM/latest/APIReference/API_SimulatePrincipalPolicy.html), which evaluates the principal's own policies, a user's groups' policies, and any service control policy on its account without assuming a role. A service-linked role is the one exception, as the bullet on AWS's own service-linked roles under step 1 below says.
4. The simulator names every condition key in a principal's policies, including keys of statements that cannot grant a read of the key, such as one on a metric's namespace. So where a denial names keys the simulator was not given, the check reads the principal's policies, a user's groups' included, and [simulates](https://docs.aws.amazon.com/IAM/latest/APIReference/API_SimulateCustomPolicy.html) their widest reading: every allow with its condition removed, and only the denies that carry none. No missing condition value can grant more than that reading. So the role holds where even that refuses every read and names no key it lacks. Otherwise its line fails. A key the widest reading still lacks, such as one a policy variable in a resource names, fails it too, and the line names the keys.
5. `SimulateCustomPolicy` takes no policy document longer than 131,072 characters, and answers `ValidationError` to a longer one. The AWS managed policy of `AWSServiceRoleForSupport` is longer, at 161,934 characters as the check sends it, so on shadow's run of 2026-12-14 that role's line failed with `the simulator gave no answer (ValidationError)`. So a document over the limit goes to the simulator as one document per statement, all in the same call. IAM combines the statements of several policies the way it combines those of one, so a deny in one piece still wins over an allow in another, and the answer is the one the whole document would get. A statement still over the limit, or a document over it with no statements, is not sent. The line then fails with `its policies could not be read or simulated (a policy statement over the simulator's limit)`, or with `(a policy document over the simulator's limit with no statements)` in place of the last part, and comes back the same on every run.

Sign in with `aws login --profile ithildin-owner` first, and run each step from a checkout of `main` on the laptop. Each step ends by printing its exit code.

- A step held where it ends `exit 0` and the last item below does not cover it. Every line of a check then starts `held` or `service-linked`.
- A step failed where a line starts `FAILED`, and it then ends `exit 1`, unless every such line got no answer, as the last item below says. That holds whatever checkout the run came from, so a read let through from an old checkout still fails the step. Each such line says what was tried and what came back. Step 1 names the failures expected today. Any other failed line goes on [#324](https://github.com/l3a0/ithildin-runtime/issues/324) as it stands, with an IAM user's name left out, because the issue is public.
- A line starting `service-linked` names one of AWS's own roles whose policy grants a read. It does not fail the step, as step 1 says.
- Any other output checked nothing, and the run is not recorded. That covers a line starting `unrun`, which ends `exit 2`, a `usage:` error, an error from uv or Python with no `FAILED` line, such as one from a folder that is not an up-to-date checkout of `main`, and a shell's error with no `exit` line at all. It covers a step 1 that ends `exit 0` with no line starting `held: every IAM user is simulated` too, which only a checkout older than the check that lists users gives, so pull `main` before the next run. It also covers a `FAILED` line that got no answer, as `answered no answer`, `answered ThrottlingException`, `the simulator gave no answer` or `could not be read or simulated` do. Read the error, sign in again or fix the command or the checkout, and run the step again. Where the same `FAILED` line comes back on that run, the step failed.

The drill is recorded as held only where every step held. Until the account holds its service control policy, by [Attach each account's service control policy](#attach-each-accounts-service-control-policy), step 1 fails on the owner's role, so a step 1 that ends `exit 0` before then means the check did not work, and that run is not recorded.

A line or a note from this drill that goes on an issue leaves out an IAM user's name, because this repository's issues are public. That holds for every record of it, here, in [Attach each account's service control policy](#attach-each-accounts-service-control-policy) and in [Change an account's service control policy](#change-an-accounts-service-control-policy). Wherever step 1 lists more than `0` users and every user's line starts `held`, the users do not fail the run, and its count goes on [#324](https://github.com/l3a0/ithildin-runtime/issues/324) too, naming no user, for the owner to remove each user or make it in a file under `infra/`.

1. **Every role in shadow's account but execution's, and every IAM user.** The check lists every role, AWS's own service-linked roles included, and leaves out only execution's, by its full ARN. It lists every IAM user too. Where the listing holds no execution role of the environment's name, it prints `unrun: the account holds no role ithildin-<environment>-execution` and reads nothing, because the profile then reaches some other account, or the environment's bootstrap has not been applied. For each other role and each user it asks the simulator whether that principal may read the key or its history, or read every parameter under `/`, `/ithildin`, `/ithildin/shadow` or the broker path. Then its own session, under the owner's role, makes five reads itself: the key twice, its path, `/` recursively and its history.

   ```bash
   uv run --locked --extra ithildin python -m ithildinruntime.runtime.key_read inside --environment shadow --profile ithildin-shadow; echo "exit $?"
   ```

   Expect one line for each role but execution's, one for each user, then `held: every IAM user is simulated: <n> listed`, then five for the session's own reads, every line starting `held` or `service-linked`, and `exit 0`. Two kinds of line differ from that today. No file under `infra/` makes an IAM user, so a user's line names one someone made by hand. Where it lists any, the paragraph before step 1 says where the count goes. A run that ends `exit 0` with no `every IAM user is simulated` line checked no user, as the last rule above says.

   - **The owner's role, `OrganizationAccountAccessRole`, holds only once the account holds its service control policy.** The role's own policy is AWS's `AdministratorAccess`, so only the account's policy, which [#479](https://github.com/l3a0/ithildin-runtime/issues/479) builds, refuses it the broker path. That policy reads the caller's role by the `aws:PrincipalArn` key, which IAM's simulator fills in itself, so the check sees the policy as a real call does. Before the policy is attached, expect the role's line and the session's five reads to fail, and the drill to be recorded as failed. A `held` on any of those six lines before then means the check did not work, because the role is known to be allowed.
   - **AWS's own service-linked roles, at the path `/aws-service-role/`, show apart where AWS's policy grants a read.** Their names usually start `AWSServiceRoleFor`, but the check goes by the path. [AutoScalingServiceRolePolicy](https://docs.aws.amazon.com/aws-managed-policy/latest/reference/AutoScalingServiceRolePolicy.html) and [AmazonSSMServiceRolePolicy](https://docs.aws.amazon.com/aws-managed-policy/latest/reference/AmazonSSMServiceRolePolicy.html) each allow `ssm:GetParameters` on every parameter, so their lines start `service-linked` where shadow's account holds the role. The run on 2026-12-04 printed one, for Auto Scaling's. Only the AWS service can assume such a role, and nobody can widen its policy. The routes they leave rest on the account's service control policy, which [#479](https://github.com/l3a0/ithildin-runtime/issues/479) builds. A launch template that names the key as its image would have Auto Scaling read it, and the policy refuses a change to a launch template, an image or the VM's group to every principal but the owner's role and the VM change credential. A maintenance window's task that names no role of its own would run under Systems Manager's, and the policy refuses a maintenance window to every principal but the owner's role. A service control policy binds no service-linked role in a real call, yet the simulator applies the account's policy to one. On paper's run of 2026-12-05, Auto Scaling's line moved from `service-linked` to `held` once paper's policy was attached. So the check judges a service-linked role by its own policies alone, through [SimulateCustomPolicy](https://docs.aws.amazon.com/IAM/latest/APIReference/API_SimulateCustomPolicy.html), which no service control policy enters, and its line says what the role may read in a real call whether or not the account holds a policy. Each line that started `service-linked` before an attach must still start `service-linked` after it, and [What the drill after an attach shows](#what-the-drill-after-an-attach-shows) says what a `held` there means. A service-linked role whose simulation left out a decision, or gave no answer, still fails.

2. **The roles of another account.** The test account's owner role may do anything in its own account until test's account holds its service control policy, so until then only shadow's side can refuse its read. Once it does, read this step as [The drill's read from another account once both accounts hold a policy](#the-drills-read-from-another-account-once-both-accounts-hold-a-policy) says. The check reads the key by its full ARN, which is the only name a read across accounts takes. It runs under the test account's profile from [Reach the test account](#reach-the-test-account), called `ithildin-test` here.

   ```bash
   shadow=$(aws sts get-caller-identity --profile ithildin-shadow --query Account --output text)
   uv run --locked --extra ithildin python -m ithildinruntime.runtime.key_read outside --environment shadow --key-account "${shadow:?}" --profile ithildin-test; echo "exit $?"
   ```

   Expect three lines starting `held`, and `exit 0`. A run on 2026-12-04 answered `AccessDeniedException` to all three, so Parameter Store refuses a read from another account rather than answering `ParameterNotFound`. A line that answers `ParameterNotFound` or anything else fails, and its answer goes on [#324](https://github.com/l3a0/ithildin-runtime/issues/324).

3. **marketlake's account.** marketlake's account holds `marketlake-key-read-drill`, a role made for this drill by [l3a0/marketlake#1060](https://github.com/l3a0/marketlake/issues/1060). It allows only `ssm:GetParameter`, `ssm:GetParameters` and `ssm:GetParameterHistory` on `/ithildin/*/broker/key`, denies every `kms:` and `sts:` action, and only `ithildin-owner` may assume it. The owner reaches it through a profile of the same name whose `source_profile` is `ithildin-owner`, as marketlake's [The broker key drill's role](https://github.com/l3a0/marketlake/blob/main/infra/README.md#the-broker-key-drills-role) says. On 2026-12-04 a read under that profile of a key that does not exist in marketlake's account answered `ParameterNotFound`, so marketlake's account lets the role's read through, and a refusal this step sees comes only from the key's account. The drill reads with `WithDecryption` false, so the role's deny on `kms:` decides none of its answers. A change to that role could make marketlake's account refuse a read first, with the same `AccessDeniedException`, and the step would then pass while checking nothing. So each run passes `--probe-own-account`, which first makes the step's three reads of `/ithildin/probe/broker/key`, a key that exists in no account, in marketlake's own account and in the environment's region. Each must be let through there: GetParameter and GetParameterHistory answer `ParameterNotFound`, and GetParameters answers with no error. Where one answers anything else, the command prints a line starting `unrun` that names the answer's code, reads nothing more, and ends `exit 2`, so the step checked nothing. Only `AccessDeniedException` there means the role changed, and that goes on [#324](https://github.com/l3a0/ithildin-runtime/issues/324), as does a line starting `unrun: RoleNotOpened` that names `AccessDenied`, where the role could not be assumed at all. A line that says a call found `/ithildin/probe/broker/key` means someone made that key in marketlake's account. The drill role cannot remove it, so it goes on [#324](https://github.com/l3a0/ithildin-runtime/issues/324) too, for the owner to have it removed in marketlake's account, and every run stops on the same line until then. An expired sign-in stops before the probe, on a line starting `unrun` that names `ExpiredToken`, `TokenRetrievalError` or `NoLogin`, and is fixed by `aws login --profile ithildin-owner` and run again. Any other code, such as `answered no answer`, is run again. The probe reads only in marketlake's own account, so it cannot show that the role still reaches another account. That rests on the role's published policy, which marketlake's test `drill_role_is_exactly_the_reviewed_role` pins.

   Run it once for each environment's key.

   ```bash
   shadow=$(aws sts get-caller-identity --profile ithildin-shadow --query Account --output text)
   uv run --locked --extra ithildin python -m ithildinruntime.runtime.key_read outside --environment shadow --key-account "${shadow:?}" --profile marketlake-key-read-drill --probe-own-account; echo "exit $?"
   ```

   ```bash
   paper=$(aws sts get-caller-identity --profile ithildin-paper --query Account --output text)
   uv run --locked --extra ithildin python -m ithildinruntime.runtime.key_read outside --environment paper --key-account "${paper:?}" --profile marketlake-key-read-drill --probe-own-account; echo "exit $?"
   ```

   Expect, for each, three lines starting `held`, and `exit 0`, as step 2 does. A line that answers `ParameterNotFound` or anything else fails, and its answer goes on [#324](https://github.com/l3a0/ithildin-runtime/issues/324).

##### Roles the drill covers without a read

1. **A role at another path that reuses execution's name.** IAM refuses a second role of one name in one account, whatever its path, as [CreateRole](https://docs.aws.amazon.com/IAM/latest/APIReference/API_CreateRole.html) says, so shadow's account cannot hold one beside execution's. A role of that name in another account is refused because shadow's parameter grants no other account anything, which is the refusal step 3 tries from marketlake's account, and step 2 tries while the calling account holds no policy of its own, as [The drill's read from another account once both accounts hold a policy](#the-drills-read-from-another-account-once-both-accounts-hold-a-policy) says. In shadow's own account the only role of that name is execution's own, and step 1 leaves out exactly its ARN at the root path. The account's service control policy, from [#479](https://github.com/l3a0/ithildin-runtime/issues/479), names execution's role at the root path, with any account, as [What guards the key inside each environment's account](architecture/07-deployment.md#what-guards-the-key-inside-each-environments-account) says.
2. **marketlake's other roles.** marketlake's account is another account, and neither shadow's nor paper's parameter grants another account anything, so step 3's refusal under `marketlake-key-read-drill` stands for every other role there. The drill makes no read under the owner's sign-in to marketlake's account, which is its root user.

Record with `--drill broker-key-read`, naming a session whose plan is stored, as [Record a drill](#record-a-drill) says.

#### Drill writing the protected stores

`ithildin-<e>-protected-stores` refuses changes to shadow's or paper's runtime bucket to every principal of the account but those it spares. A mistake in what it spares refuses one of the journal's writers a journal write, and the account halts during a session. So the drill shows, for every role and IAM user in the account, three things.

1. **The journal's writers are let through their journal entries.** The drill names them itself from the table in [The runtime's credential does only what the rules need](architecture/07-deployment.md#rule-5-the-runtimes-credential-does-only-what-the-rules-need), not from the file: execution, monitoring and the supervisor. It also names one role that table leaves out, the apply role on shadow and the VM change role on paper, because each file still spares it until [#805](https://github.com/l3a0/ithildin-runtime/issues/805) takes that exemption out of both files. Each must be let through entry 2, `000000000002.json`, under `journal/drill/` and under each of the environment's accounts, such as `journal/shadow1/`. The owner's role must be let through those keys and entry 1, the first-start record. So a file that leaves a writer out fails, whether or not the writer holds a journal grant today. An account that lacks one of these roles at its root path is not run, and the `unrun` line names the role.
2. **Every write the principal's own policies grant on the bucket is let through**, whatever the file says. Those grants are the rows of that table, such as execution's `journal/shadow1/*`. The drill asks each grant at one key it names, such as `journal/shadow1/000000000002.json`, so a refusal of only some of a grant's keys can pass. It reads grants on the bucket alone, so a grant to change the monitoring or supervisor role, or to create an access point, is checked only as the next check asks it. A grant on every resource, such as the owner's administrator access, names no key of the bucket, so the next check covers it instead.
3. **What the file refuses the principal is refused, and what it spares is let through.** For each statement of the file, the drill asks every action the statement's patterns stand for on a key each of its resources names, such as `journal/drill` for `journal/*`. A pattern that stands for no action on a role, such as `iam:Add*`, refuses nothing on a role, and the drill does not ask it.

It reads and writes no object. It lists the account's roles and users, reads their policies, and asks IAM's policy simulator, under a session that may do only that and denies every `sts:`, `kms:` and `s3:` action, as step 2 of [Drill reading the broker key](#drill-reading-the-broker-key) says for that drill. It runs in two ways.

1. **With `--before-attach`**, it judges the file alone, as AWS's `FullAWSAccess` would stand beside it, through `SimulateCustomPolicy`. So before the attach it shows that the file spares the journal's writers and every grant the account holds today. On 2026-12-14, with the drill at commit `2a2ec12`, this held on every line, for shadow's 23 roles and paper's 25.
2. **Without it**, it reads the organization's decision from `SimulatePrincipalPolicy`, which applies every service control policy the account holds, the broker key's included. Before the attach every refusal shows as `let through` and the run fails. After it, the run shows what the attached policy does.

IAM's simulator gives the organization's decision once for each action over every resource a call names, as a run on shadow on 2026-12-14 showed, so each call names one resource. A run on shadow takes about 15 seconds. Sign in with `aws login --profile ithildin-owner` first, and run from a checkout of `main` on the laptop, with `e` set to `shadow` or `paper`.

```bash
uv run --locked --extra ithildin python -m ithildinruntime.runtime.store_write --environment "$e" --profile "ithildin-$e" --policy "infra/organization/protected-stores/$e.json" --before-attach; echo "exit $?"
uv run --locked --extra ithildin python -m ithildinruntime.runtime.store_write --environment "$e" --profile "ithildin-$e" --policy "infra/organization/protected-stores/$e.json"; echo "exit $?"
```

Read a run this way.

- **It held** where every line starts `held` or `service-linked`, the last starts `held: every role and IAM user is simulated`, and it ends `exit 0`.
- **A `FAILED` line naming `refused`** names a write the account's policies, or the file, refuse that the principal must make. On a writer, that writer halts once the policy is attached.
- **A `FAILED` line naming only `let through`** names a refusal the account does not make, which every run without `--before-attach` shows before the attach.
- **It checked nothing** where a `FAILED` line says `the simulator gave no answer` or `could not be read`, where a line starts `unrun`, which ends `exit 2`, or where no `exit` line printed. Fix what it names, such as by `aws login --profile ithildin-owner`, and run again.
- **A line starting `service-linked`** names one of AWS's own roles, which no service control policy binds in a real call. It does not fail the run.

Record a run without `--before-attach` with `--drill protected-stores-write` on the account it judged, `shadow1` or `paper1`, naming a session whose plan is stored, as [Record a drill](#record-a-drill) says. Record the run that settles each step, and not each run made again within a wait or a run that checked nothing. A run with `--before-attach`, and a run made while the policy is detached, as in step 3 of [Detach a policy that refuses too much](#detach-a-policy-that-refuses-too-much), are recorded on [#479](https://github.com/l3a0/ithildin-runtime/issues/479) instead, because neither shows what the attached policy does. A note or a line on an issue names no account id and no IAM user's name.

#### Drill an absent switch

A read of an absent switch must answer "no such blob", because "access denied" reads as a store that does not answer, which halts. Execution's and the supervisor's roles read the switch, and hold the right to list the bucket that makes S3 say a key is missing. Run it while no switch is set, which `uv run --locked --extra ithildin ithildin status --account shadow1` shows, in the containers of those two components. Where a switch is set, run the drill in a later session, and never clear a switch for it.

```bash
for c in ithildin-supervisor ithildin-execution-1 ithildin-execution-2; do echo "== $c"; sudo docker exec "$c" python -m ithildinruntime.runtime.drill switch --container "$c"; done
```

Expect `held` and "no such blob" in each. Record with `--drill absent-switch`.

#### Drill an absent partition

The data worker reads marketlake's bucket under the grant [Who can read marketlake's bucket](architecture/07-deployment.md#who-can-read-marketlakes-bucket) describes. A partition marketlake never wrote must read as "no such blob", and a live segment must read again at the version its first read named. Run it on a session day after marketlake's first capture, so the day's folder of live segments, under `<prefix>-live/journal/`, holds segments. It holds after the close too, until the stop timer removes the containers at 17:30 New York time. It fails on a weekday market holiday, when the folder is empty.

```bash
sudo docker exec ithildin-data-1 python -m ithildinruntime.runtime.drill partition --container ithildin-data-1
```

Expect three lines, each starting `held`: the absent partition, the listing of the day's live segments with its count, and the segment read again at its version. Record with `--drill absent-partition`.

#### Drill the push topic

The row sends three pushes, and each must arrive on the phone on shadow's own topic and on no other, such as marketlake's. Then it asks IAM which roles may read the address. Keep the phone's subscriptions to every topic it holds open while they run. No command prints the address. On paper, step 8 of [Start paper's VM after the first promotion](#start-papers-vm-after-the-first-promotion) gives paper's names for these steps.

1. **Through the stored address.** From the laptop, read the address into a variable without printing it, post one line to it, and expect `200`.

   ```bash
   address=$(aws ssm get-parameter --profile ithildin-shadow --region us-east-1 --name /ithildin/shadow/heartbeat/push_topic --with-decryption --query Parameter.Value --output text)
   curl -s -o /dev/null -w '%{http_code}\n' -d "ithildin shadow: drill of the push topic through the stored address" "$address"; unset address
   ```

2. **Through the CloudWatch route.** Set the session-ready check's ready alarm to `ALARM`, and expect the ready page with that reason in its last line. CloudWatch sets the alarm back to `OK` at its next evaluation, within about a minute.

   ```bash
   aws cloudwatch set-alarm-state --profile ithildin-shadow --region us-east-1 --alarm-name ithildin-shadow-session-ready-shadow --state-value ALARM --state-reason "drill: a push through the session-ready route"
   ```

3. **Through the dead-man check's integration.** On healthchecks.io, open the check `ithildin-shadow-shadow`, read that its only integrations are email and shadow's ntfy, and send that ntfy integration's test notification.
4. **On no other topic.** Check that no other topic the phone holds, marketlake's and the other environments' among them, received any of the three.
5. **Only the VM's role reads the addresses.** The VM's role reads the push and ping addresses at boot, and no other role or user of the account reads them directly. It writes the push address into the host's own file and the forwarder's, and both into monitoring's, which `tests/test_provision.py` checks. The push address also sits in EventBridge's destination for the session-ready route, and CloudTrail records the call that set it. So `runtime/address_read.py` asks IAM's policy simulator, for every role and user of the account, whether it may read either parameter, a folder above them, the destination by its ARN with or without its id, or CloudTrail's events. It leaves out `OrganizationAccountAccessRole`, which is the owner's, and AWS's own service-linked roles. It runs under the owner's role, narrowed to IAM's reads and the destination's description, so it changes nothing. It makes a few hundred calls, waits and retries where IAM slows it, and prints nothing until the end, so expect a minute or two of silence.

   ```bash
   uv run --locked --extra ithildin python -m ithildinruntime.runtime.address_read --environment shadow --profile ithildin-shadow; echo "exit $?"
   ```

   Expect one line for each role and user, then `held: every IAM user is simulated: <n> listed`, every line starting `held`, and `exit 0`. The line for `ithildin-shadow-vm` names its four reads, `ssm:GetParameter` and `ssm:GetParameters` on `heartbeat/dead_man` and `heartbeat/push_topic`.

   - **A line starting `held` that ends `(values not given: ...)` still holds.** The simulator names every condition key in a principal's policies and in the account's service control policy, such as `aws:TagKeys` and `ec2:CreateAction`, even where the statement cannot grant any of these reads. So for such a refusal the check simulates the principal's policies at their widest, by the same rule as [Drill reading the broker key](#drill-reading-the-broker-key): every allow with its condition removed, and only the denies that carry none. No missing value can grant more than that. The line holds only where that reading refuses every read the principal must not make, and lacks no value on one. A policy longer than the simulator takes goes to it one statement per document, by the same rule as that drill.
   - **A line starting `FAILED` fails the run, which ends `exit 1`.** A line that names what the role or user may read, what the VM's role may not read, or that the widest reading grants a read or still lacks a value, is a finding. A finding ends step 5, and the drill is recorded failed then, whatever a later run prints. A line that says the simulator gave no answer, `no decision on` a read, the simulation of its widest policies left out a decision, or its policies could not be read or simulated, checked nothing for that principal, so run the step again. A line whose policies could not be read or simulated because `a policy statement over the simulator's limit` comes back the same on every run, so it is a finding.
   - **A line starting `unrun` checked nothing, and the run ends `exit 2`.** The line names the cause, such as an expired sign-in, a throttled listing of roles (`IamUnanswered: Throttling`) or of users (`the listing of IAM users answered Throttling`), a destination that could not be described, or an account that holds no `ithildin-shadow-vm`. Fix the cause and run the step again. Any other output, such as an error from uv or Python, checked nothing too. A line from uv starting `warning:` is not the check's, and changes nothing.

   `tests/test_shadow_bootstrap.py`'s `test_no_role_but_the_vms_reads_the_push_or_ping_address` checks the same of the roles the bootstrap writes, and `tests/test_address_read.py` checks that the step asks the same reads. Both checks cover direct reads in the account alone. A role that chooses what the VM runs reaches what the VM reads, by design. On shadow the apply role launches an instance with the VM's role, and the deploy role writes the pin that names the image monitoring and the forwarder run. On paper the VM change role launches, and the promotion role writes the pin. healthchecks.io keeps both addresses too, outside IAM, which step 3 reads.

Record the drill once: when a run of step 5 prints a finding, when one holds, or when the person running the drill stops for the day with neither. Record with `--drill push-topic --outcome held --push arrived` only where all three pushes arrived on shadow's own topic and none on any other, and a run of step 5 ended `exit 0` with every line of the check starting `held`, with no finding before it. Record with `--outcome failed` otherwise: where a run of step 5 printed a finding, or no run held before the person stopped, with `--push missing` where a push did not arrive on shadow's topic alone, and with `--push arrived` where only step 5 failed. The note names each role whose line was a finding or did not hold, and how many users, says in plain words why step 5 did not hold or which push did not arrive, and quotes no line, since a destination's line holds an id and a user's name may be an email address, both of which the note check refuses. The run of 2026-12-02, recorded on [#323](https://github.com/l3a0/ithildin-runtime/issues/323), counts for no gate, because it left no record in the bucket.

#### Drill a stored halt

The row `A stage stored a halt that names no earlier one` asks for one stage's own halt to reach the phone from a running shadow. Shadow's simulated broker takes an order only on a day the plan sends one, so a halt on the order path cannot be planted on demand. The hard caps blob is the one input every decision reads that only the owner writes: execution's recover stage parses its `limits` at each decision and halts on a field this release does not read, as `core/limits.py`'s `parse_caps` says. So the drill adds one field to `limits`, lets one decision halt on it, and puts the original bytes back. It writes nothing under `runs/` or `journal/`, and a stage's halt ends with its decision, so no `clear` follows. The field leaves the loss stop, `release_needs_blob` and `holding_causes` as they were, so no stop, release or hold changes.

Run it on a session day, once the plan is stored, in a session where no other drill acts on the decision. Shadow decides every 20 minutes, and close−20 is the session's last decision, which `uv run --locked --extra ithildin ithildin status --account shadow1` shows. Plant the field after the decision before it, at close−40, has stored its send result, so only close−20's decision reads the field. The restore then only has to land before the next session's first decision, and it goes in as soon as the halt is seen.

1. **Keep the original caps** in the machine's own config directory. The read prints the version of the caps S3 holds, and the last command prints the copy's SHA-256. Note both, and stop before step 2 unless both printed. The command refuses to overwrite an earlier copy and says so, because a second copy taken after step 2 would hold the planted field, and then neither its version nor the copy would hold the original to put back. Where a copy of this date already exists, run the drill on another session day.

   ```bash
   mkdir -p ~/.config/ithildin-runtime/drills
   test ! -e ~/.config/ithildin-runtime/drills/caps-shadow1-<YYYY-MM-DD>.json && aws s3api get-object --profile ithildin-shadow --region us-east-1 --bucket ithildin-runtime-shadow --key accounts/shadow1/caps.json ~/.config/ithildin-runtime/drills/caps-shadow1-<YYYY-MM-DD>.json --query VersionId --output text || echo "no copy taken: one of this date exists, or the read failed"
   shasum -a 256 ~/.config/ithildin-runtime/drills/caps-shadow1-<YYYY-MM-DD>.json
   ```

2. **Plant the field.** The planted caps go to a file first, and the upload runs only where `jq` read the copy and wrote them, so a missing copy uploads nothing.

   ```bash
   jq -e -c '.limits.drill_planted = "<YYYY-MM-DD>"' ~/.config/ithildin-runtime/drills/caps-shadow1-<YYYY-MM-DD>.json > ~/.config/ithildin-runtime/drills/planted-shadow1-<YYYY-MM-DD>.json && aws s3 cp --profile ithildin-shadow --region us-east-1 ~/.config/ithildin-runtime/drills/planted-shadow1-<YYYY-MM-DD>.json s3://ithildin-runtime-shadow/accounts/shadow1/caps.json
   ```

3. **Expect the halt's page** on the phone soon after close−20, the session's last decision, titled `ithildin shadow: monitoring.halt`, whose body opens `shadow monitoring: A stage stored a halt that names no earlier one`. Its reason, on the `MONITORING` line of monitoring's unit in the VM's journal, opens `execution/recover stored a halt at the decision of <time>Z: the caps blob holds 'drill_planted', which this release does not read`. Expect no other `monitoring.halt` page, because risk, portfolio and the send pass recover's halt on and monitoring pages only the halt that names no earlier one. `uv run --locked --extra ithildin ithildin status --account shadow1` shows recover halted and the stages after it halted on recover's result. Where the account holds a position, expect also, about 5 minutes after the close, the daily report's page that its `worst-loss` figure is missing, naming recover's result. With or without a position, its `fall` figure pages missing only where no earlier session stored a valuation. These pages need no action. The comparison with the replay reads the decision as matched, because the send stage halted on an input's halt, so the session holds no digest from paper.
4. **Restore the caps** by putting back the version step 1 printed, which the bucket keeps because it is versioned. Then read the caps back. The first read compares them with the SHA-256 step 1 printed, so expect `-: OK` from it, and `true` from the check that the field is gone. Take the version and the SHA-256 together from this session's step 1, because the reads compare the caps only with what is typed, and a pair copied from another day's notes passes both.

   ```bash
   aws s3api copy-object --profile ithildin-shadow --region us-east-1 --bucket ithildin-runtime-shadow --key accounts/shadow1/caps.json --copy-source 'ithildin-runtime-shadow/accounts/shadow1/caps.json?versionId=<version from step 1>'
   aws s3 cp --profile ithildin-shadow --region us-east-1 s3://ithildin-runtime-shadow/accounts/shadow1/caps.json - | shasum -a 256 -c <(echo "<SHA-256 from step 1>  -")
   aws s3 cp --profile ithildin-shadow --region us-east-1 s3://ithildin-runtime-shadow/accounts/shadow1/caps.json - | jq '.limits | has("drill_planted") | not'
   ```

   Where the copy fails or either read does not print what it should, upload step 1's copy instead and run the two reads again. The command names the copy once, and uploads it only where it still has the SHA-256 step 1 printed.

   ```bash
   copy=~/.config/ithildin-runtime/drills/caps-shadow1-<YYYY-MM-DD>.json; echo "<SHA-256 from step 1>  $copy" | shasum -a 256 -c && aws s3 cp --profile ithildin-shadow --region us-east-1 "$copy" s3://ithildin-runtime-shadow/accounts/shadow1/caps.json
   ```

   Do this before the next session's first decision. Where the caps are not restored by then, that decision halts too and pages again, because a halt's page is claimed once in each run and each session is a run of its own. Record the drill for that session too, with `--outcome failed`.

Record with `--drill stored-halt --push arrived` where every expectation of steps 3 and 4 held, which includes the halt's page arriving on shadow's own topic and no other `monitoring.halt` page coming from that decision. Record with `--outcome failed` otherwise, with `--push arrived` or `--push missing` as the halt's page came, and say in the note which expectation did not hold.

#### Drill a supervisor restarted mid-run

Slice 1 runs one supervisor, so while the host restarts it nothing watches the run. The drill shows the restart holds nothing and pages, and that the run goes on. [Rule 7: systemd keeps every process running, up to a limit](architecture/07-deployment.md#rule-7-systemd-keeps-every-process-running-up-to-a-limit) gives the reasoning. Run it during a session, after the plan is stored, between two of the session's decisions, once the earlier one's send result is stored and at least 5 minutes before the next, which `uv run --locked --extra ithildin ithildin status --account shadow1` shows. Shadow decides every 20 minutes, from 10:00 to close−20 New York time. The restart spends one of the supervisor's three restarts that day. A VM replaced between steps 1 and 6 takes the count and the second start record's boot with it, so run the drill again on a later date, as [When a merge replaces the VM during a drill](#when-a-merge-replaces-the-vm-during-a-drill) says.

1. **Read the restarts already spent today.** `sudo systemctl show ithildin-supervisor.service -p NRestarts` prints the count since the unit last started fresh. Run the drill only at `NRestarts=0`, so the kill cannot reach the unit's limit.
2. **Kill the supervisor's container.** Its unit's process ends on the kill, so the host restarts the unit after 15 seconds.

   ```bash
   sudo docker kill ithildin-supervisor
   ```

3. **Expect the restart's page** on the phone, titled `ithildin shadow: ithildin-supervisor.service failed and restarts`.
4. **Expect the supervisor running again** and one restart counted: `sudo systemctl show ithildin-supervisor.service -p ActiveState -p NRestarts` prints `NRestarts=1` and `ActiveState=active`. Where it prints `ActiveState=failed`, the unit reached its limit and nothing watches the run, so clear it and start it at once, as [What each exit code means](#what-each-exit-code-means) says, with `sudo systemctl reset-failed ithildin-supervisor.service` and then `sudo systemctl start ithildin-supervisor.service`, and record the drill as failed.
5. **Expect no hold.** A restart on the same boot holds nothing, so the supervisor stored a second start record on this boot, and no new halt stands. From the laptop, the listing below shows `000002.json` under this boot's id, and `uv run --locked --extra ithildin ithildin halt explain --account shadow1` lists no halt whose cause is `unclean_stop`.

   ```bash
   aws s3 ls --profile ithildin-shadow --region us-east-1 --recursive s3://ithildin-runtime-shadow/runs/shadow/<YYYY-MM-DD>/starts/
   ```

6. **Expect the run to go on.** After the next decision, `uv run --locked --extra ithildin ithildin status --account shadow1` shows its stages' results, and after the close, the run's stop.

The row's third expectation, that a deadline which lapsed while the supervisor was down halts the run once it is back, needs an order left in doubt. Shadow's simulated broker leaves one only where a drill's faults blob loses its request, and this drill writes no blob. `tests/test_supervisor.py`'s `test_a_deadline_that_lapses_while_the_supervisor_is_down_halts_the_run_once_it_is_back` holds it. Say so in the note, and record with `--drill supervisor-restarted --push arrived` where steps 3 to 6 held.

#### Drill the late cancel under a pulled switch

The kill switch's pass pages a cancel it waits on that is still pending past its deadline, and the paper gate needs that page seen on a phone from a running worker. Alpaca's paper account cannot hold a cancel unconfirmed on demand, so the drill runs on shadow, whose simulated broker reads a fault from the run's own faults blob at each build. The fault `lose_confirmation` lands the cancel and loses its answer and every lookup of the order until an end the blob names, so the pass cannot confirm the cancel, the deadline passes, and from the end the pass's own lookup settles it. [The kill switch's late-cancel row](halts-and-drills.md#alarms-on-the-order-path) says what the page holds, and `tests/test_drill_faults.py` runs these steps in a backtest.

The drill runs from the laptop, in a weekday session, and only that session's order is lost to it. Shadow runs the drill strategy `drill_rest` alone. It decides every 20 minutes and alternates between one share of GLD and none, as `src/ithildinruntime/strategies/drill_rest.toml` says, so each decision sends one order of one share. Its decision at close−20, the session's last, sends a market-on-close order that rests until the close, a sale on a full day and a buy on a half day, and every earlier decision sends a market order that fills at once. The drill cancels the market-on-close order, so the book stays where it was, and the next session trades again from its first or second decision. So the drill can run again the next session. Its times are counted from the close. In December the close is 21:00 UTC on a full day and 18:00 UTC on a half day, and from New York's change of clocks in March to the one in November each is an hour earlier in UTC.

**Table:** The drill's times in December

| When | Full day | Half day, such as 24 December | What happens |
| --- | --- | --- | --- |
| close−20 | 20:40 UTC | 17:40 UTC | The session's last decision sends its market-on-close order |
| close−15 | 20:45 UTC | 17:45 UTC | The last moment to pull, so the pull's deadline falls before the fault's end |
| close−12 | 20:48 UTC | 17:48 UTC | The fault's end |
| close−11 | 20:49 UTC | 17:49 UTC | Clear the switch, once the pass has settled the order |
| close−10 | 20:50 UTC | 17:50 UTC | The cancel cutoff, the latest end the blob takes |

Before close−20, check out the commit shadow's release was built from, so step 2's check reads the blob as shadow will. The run's plan names the release from the session's start. The bucket's pin does not, because a merge can move it during the session. Read the plan's `release`, then that release's deploy record's `commit`, and make a worktree at that commit with the `ithildin` extra installed, from the `main` checkout. Run the drill only where that commit holds the named entries, which `grep -c '"--name", required=True' ../shadow-release-<commit>/src/ithildinruntime/runtime/ithildin/__init__.py` shows by printing a count above 0, because an older release's clear takes no `--name`, so the drill's pull would stand as `unnamed`, which only the owner clears. It must also hold the page step 4 ends with, which `grep -c 'monitoring.switch-pulled' ../shadow-release-<commit>/src/ithildinruntime/monitoring/alarms.py` shows by printing a count above 0. However the drill ends, recorded or not, remove the worktree from the `main` checkout once it is over, with `git worktree remove ../shadow-release-<commit>`, so the next drill on that release can make it again.

```bash
aws s3 cp --profile ithildin-shadow --region us-east-1 s3://ithildin-runtime-shadow/runs/shadow/<YYYY-MM-DD>/plan.json - | jq -r .release
aws s3 cp --profile ithildin-shadow --region us-east-1 s3://ithildin-runtime-shadow/release/deploys/<release>.json - | jq -r .commit
git fetch origin && git worktree add ../shadow-release-<commit> <commit> && cd ../shadow-release-<commit> && uv sync --locked --extra ithildin
```

1. **Find the drill strategy's order.** Start no drill while `ithildin status --account shadow1` shows the kill switch pulled, because step 5 reads the line of the clear that deletes the switch, and a clear deletes only where its own entry is the last. After the decision at close−20, read the send stage's outcome, with the session's New York date and the decision's UTC time as `YYYYMMDDTHHMMSSZ`, and expect one client order id, `ith-drill_rest-<decision>-01`. None means the decision sent nothing, because it halted, or because the decision before it sent no order or its order did not fill, so this one found nothing to change, so `ithildin status --account shadow1` says which, the session is no drill, and nothing is recorded.

   ```bash
   aws s3 cp --profile ithildin-shadow --region us-east-1 s3://ithildin-runtime-shadow/runs/shadow/<YYYY-MM-DD>/<decision>/execution/send/outcome.json - | jq -r '.body.entries[0].orders[] | select(.state == "Acknowledged") | .client_order_id'
   ```

2. **Write the fault in a file and check it.** Name one of those ids, with the end at close−12 from the table, as a UTC time such as `20:48:00` on a full December day. The check prints the fault, or why the blob would be refused. Run it from the worktree of shadow's release. A blob under `runs/` cannot be rewritten, and one shadow refuses halts each later decision of that run, so check before writing.

   ```bash
   f=$(mktemp); printf '{"format": 1, "cancels": {"<client order id>": {"fault": "lose_confirmation", "until": "<YYYY-MM-DD>T<close−12 as HH:MM:SS>Z"}}}' > "$f"
   uv run --locked python -c 'import sys; from ithildinruntime.execution.brokers.faults import read_drill; print(read_drill(open(sys.argv[1], "rb").read()))' "$f"
   ```

3. **Write the blob, then pull at once, by close−15.**

   ```bash
   aws s3api put-object --profile ithildin-shadow --region us-east-1 --bucket ithildin-runtime-shadow --key runs/shadow/<YYYY-MM-DD>/drills/faults.json --body "$f" --if-none-match '*' \
     && uv run --locked --extra ithildin ithildin switch pull --account shadow1 --name late-cancel-drill --reason "late-cancel drill, step 3; ends at step 5's last clear"
   ```

   The tool waits two minutes for `switch_done`, finds none, says to pull the switch again and exits with code 4. Do not pull again: the drill expects the cancel unconfirmed. Then run `ithildin status --account shadow1`, which shows the entry `late-cancel-drill` and no other.

   Where the write fails, the `&&` skips the pull. The write is create-only, so `PreconditionFailed` means the run holds a blob already, and a write that got no answer may have landed. So, only then, read the key.

   ```bash
   aws s3api get-object --profile ithildin-shadow --region us-east-1 --bucket ithildin-runtime-shadow --key runs/shadow/<YYYY-MM-DD>/drills/faults.json "$f.got" >/dev/null && cmp "$f" "$f.got" && echo "the blob step 2 checked"
   ```

   Where it prints `the blob step 2 checked`, pull with this command alone, since the first command's `put-object` refuses again and its `&&` skips the pull, and go on.

   ```bash
   uv run --locked --extra ithildin ithildin switch pull --account shadow1 --name late-cancel-drill --reason "late-cancel drill, step 3; ends at step 5's last clear"
   ```

   Where `cmp` says the files differ, the run holds another blob, so pull with that command alone, leave its entry, run step 2's check on `"$f.got"` to read the fault it holds, tell the owner that the run holds a blob other than step 2's, and stop. Where `get-object` says `NoSuchKey`, no blob landed and nothing was pulled, so stop. Where it prints any other error, read again once the store answers, and where it still cannot read the key, pull with that command alone, leave its entry, tell the owner that the blob may have landed, and stop.
4. **Expect the pages in this order.**
   1. Within seconds, a page titled `ithildin shadow: execution.switch-not-done`, that the kill switch's pass met a fault. Its reason, on the `ALARM` line of execution's journal, names the failed lookup of the order the blob names.
   2. No late-cancel page before the deadline, 2 minutes after the pull's first cancel.
   3. From about the deadline, four pages in no set order.
      - The late-cancel page, titled `ithildin shadow: execution.switch-cancel-late`. Its reason, on the `ALARM` line of execution's journal, names the order's client order id and its broker id.
      - The supervisor's page, titled `ithildin shadow: supervisor.cancel-unsettled`, that it halted the run on a cancel left `CancelSent` past its deadline.
      - The host's page, titled `ithildin shadow: ithildin-supervisor.service failed and stays down`, because the supervisor then exits with code 3, which the host does not restart. Do not start the unit again, because the run's halt still stands and a start in this session stops again. Step 6 takes its place.
      - Monitoring's page, titled `ithildin shadow: monitoring.switch-late`, that the kill switch was pulled and execution has not journaled its cancels done within the deadline. Do not follow its step, which on shadow says to pull the switch again at once, because the drill expects the cancel unconfirmed until the fault's end. Monitoring counts its 2 minutes from the pull, not from the pull's first cancel, so this page can come seconds before the others or after them. Where the channel refused it, monitoring sends it again, so it can come after the next item's page too. The record does not judge this page.
   4. From the fault's end, one new page, titled `ithildin shadow: monitoring.switch-pulled`. The pass's lookup settles the order as cancelled and journals `switch_done`, and no cancel is sent again. Monitoring finds that entry within about 10 seconds and pages that the kill switch was pulled and its cancels are done. Step 5 does not wait for the page. Where the channel refused the page, monitoring sends it again within about four minutes, after the clear too. So record the run as failed for this page only once four minutes have passed, and say in the note that it never came, because `--push` speaks for the late-cancel page alone.
5. **Clear the switch at close−11, a minute after the fault's end.** The pass looks the order up again every 10 seconds, so by then it has settled the order and journaled `switch_done`, and the clear's line says an entry "says execution's cancels for this pull were done". Where it says instead that "no entry says this pull's cancels are done", the pass has not journaled this pull's cancels as done, and the drill has failed whatever follows. Pull the switch again at once with `uv run --locked --extra ithildin ithildin switch pull --account shadow1 --name late-cancel-drill --reason "late-cancel drill, step 5; ends at step 5's last clear"`, so the pass looks the order up again, and run nothing else until the pull returns. Before close−10 the pull waits until the cutoff, and its line says whether the cancels are done. At or after close−10 it says at once that it is past the cutoff and exits with code 4, and the pass still settles the order. Ignore the pull's advice to pull again. Handle its output as step 3 says. Wait a minute after it returns, so the pass has looked the order up under the second pull, then clear again. Where the second clear also finds no entry, write the order's client order id and the clear's line in the drill record's note, because the cancel stays `CancelSent` past the run. Execution's start in the next trading session looks it up, and the supervisor halts that session only where it is still unsettled 15 minutes after the session's first supervisor start, as [A restart before the data is ready](architecture/06-runtime.md#a-restart-before-the-data-is-ready) says. Where it halts, the owner rules on the account, as [the alarms on the order path](halts-and-drills.md#alarms-on-the-order-path) say. A weekday market holiday's run is the exception: its plan holds no decision, so its start looks nothing up, yet the supervisor still halts it on the cancel once the 15 minutes pass, and the next trading session's start looks the cancel up.

   ```bash
   uv run --locked --extra ithildin ithildin switch clear --account shadow1 --name late-cancel-drill --reason "drill of the late cancel page, done"
   ```

6. **Clear the holds at the next session's start.** The run's halt holds every strategy only from the next session's start, so after that start and before its first decision, at 10:00 New York time, list the holds and clear each strategy's once. Where step 5's second clear also found no entry, first read `ithildin status --account shadow1` at or after 09:20 New York time, 14:20Z in winter and 13:20Z in summer, or 20 minutes after a later boot of the VM, so execution's start has had its 15 minutes to look the cancel up.

   1. **Status shows a halt of that session's run.** The supervisor stopped there and writes no more heartbeats. Where its reason names step 5's cancel, execution's start already looked it up and left it unsettled, so the owner rules on the account. Otherwise follow the reason rather than clearing. On a weekday market holiday that halt does not mean a lookup failed, as step 5 says, so take this step again in the next trading session.
   2. **Status shows no halt, and a heartbeat stamped at or after 09:20.** Clear the holds. Where the supervisor halts that session after the clear, follow that halt's page the same way.

   ```bash
   uv run --locked --extra ithildin ithildin halt explain --account shadow1
   uv run --locked --extra ithildin ithildin halt clear --account shadow1 <haltid> --reason "drill of the late cancel page"
   ```

Record with `--drill switch-cancel-late --session <YYYY-MM-DD> --outcome held --push arrived` where every page of step 4 but monitoring's `monitoring.switch-late` came, in the order of step 4's items, and the first clear of step 5 said an entry says the cancels were done, and with `--outcome failed` otherwise, with `--push missing` where the late-cancel page never arrived. The note says which pages came and when the order settled, or where it never settled, the order's client order id and the second clear's line, as step 5 says. Record from the `main` checkout, as [Record a drill](#record-a-drill) says, then remove the release's worktree.

#### Drill the sync thread's alarm on shadow

Execution's sync thread journals the broker's fills about once a minute between a decision's send result and the next decision, and pages once no pass has finished for 6 minutes, as [What the sync thread does between decisions](architecture/06-runtime.md#what-the-sync-thread-does-between-decisions) says. The paper gate needs that page seen on a phone from a running worker. Alpaca's paper account cannot fail its fills on demand, so the drill runs on shadow, whose simulated broker reads a fault from the run's own faults blob at each build. The fault `read_fails` on the fills fails every read of the broker's fills until an end the blob names, so each pass halts and the alarm pages, and from the end the next pass finishes. [The sync thread's row](halts-and-drills.md#alarms-on-a-fill-and-a-quote) says what the page holds, and `tests/test_drill_faults.py` runs these steps in a backtest.

Steps 1 to 4 run from the laptop, and step 5 runs in a session on shadow's VM, opened as [Open a session on shadow's VM](#open-a-session-on-shadows-vm) says. The drill needs a weekday session where no other drill writes the run's faults blob, since a blob under `runs/` is written once. Shadow's last decision of a session is at close−20, so from its send result the thread's passes run until close−4 and no later decision reads the broker. Every decision's recover and send come before the write, and the read after the close comes after the fault's end, so no decision halts on it. Its times are counted from the close, as [Drill the late cancel under a pulled switch](#drill-the-late-cancel-under-a-pulled-switch) counts them.

**Table:** The sync drill's times in December

| When | Full day | Half day, such as 24 December | What happens |
| --- | --- | --- | --- |
| close−20 | 20:40 UTC | 17:40 UTC | The session's last decision, whose send result wakes the thread |
| close−17 | 20:43 UTC | 17:43 UTC | The last moment to write the blob, so the page comes before the fault's end |
| close−8 | 20:52 UTC | 17:52 UTC | The fault's end |
| close−6 | 20:54 UTC | 17:54 UTC | Step 5's count of alarm lines starts |
| close−4 | 20:56 UTC | 17:56 UTC | The last pass that may start, and step 5's count of alarm lines ends |
| close+30 | 21:30 UTC | 18:30 UTC | The earliest the run's stop comes, which ends step 5's time |

Before close−20, make a worktree of the commit shadow's release was built from, as that drill's opening steps say, and run step 2's check from it, so the check reads the blob as shadow will. Run the drill only where that commit's `read_drill` takes format 3, which step 2's check shows by printing the fault. A refusal that lists the formats it reads without 3 means the release predates this drill, so stop. However the drill ends, remove the worktree from the `main` checkout once it is over.

1. **Wait for the send result.** After the decision at close−20, with the session's New York date and the decision's UTC time as `YYYYMMDDTHHMMSSZ`, expect this to print the result's key. Where it prints nothing by close−17, the session is no drill, and nothing is recorded.

   ```bash
   aws s3 ls --profile ithildin-shadow --region us-east-1 s3://ithildin-runtime-shadow/runs/shadow/<YYYY-MM-DD>/<decision>/execution/send/result.json
   ```

2. **Write the fault in a file and check it.** The end is close−8 from the table, as a UTC time such as `20:52:00` on a full December day. The check prints the fault, or why the blob would be refused. A blob under `runs/` cannot be rewritten, and one shadow refuses halts each later decision of that run, so check before writing.

   ```bash
   f=$(mktemp); printf '{"format": 3, "fills": {"fault": "read_fails", "until": "<YYYY-MM-DD>T<close−8 as HH:MM:SS>Z"}}' > "$f"
   uv run --locked python -c 'import sys; from ithildinruntime.execution.brokers.faults import read_drill; print(read_drill(open(sys.argv[1], "rb").read()))' "$f"
   ```

3. **Write the blob by close−17.** The write is create-only, so `PreconditionFailed` means the run holds a blob already, and the session is no drill. The last line prints the write's time in UTC. Keep it for steps 4 and 5.

   ```bash
   aws s3api put-object --profile ithildin-shadow --region us-east-1 --bucket ithildin-runtime-shadow --key runs/shadow/<YYYY-MM-DD>/drills/faults.json --body "$f" --if-none-match '*' && date -u +%T
   ```

4. **Expect the pages in this order.**
   1. Within 7 minutes of the write, from each of shadow's two execution instances, the page that execution's sync thread has finished no pass for 6 minutes. The two pages read alike, since a page names no container. Each instance's `ALARM` line in its own unit's journal names its container, `ithildin-execution-1` or `ithildin-execution-2`, and the last pass's halt, that the broker's fills failed with `TimeoutError`.
   2. No second page from either instance while the fault acts. The thread sends its alarm again each minute, and the forwarder pages one cause again only after 15 minutes, longer than the fault lasts.
   3. From the fault's end, no new page. The forwarder holds a repeat for 15 minutes, and from close−4 every pass skips, so a quiet phone does not by itself show that the thread recovered.

5. **Count the thread's own alarm lines after the fault's end.** The thread sends its alarm again each minute while no pass finishes, and each send is an `ALARM` line in its execution unit's journal. A thread that recovered finishes a pass within a minute of close−8 and sends none from close−6. One whose reads still fail sends one a minute until close−4, when its passes start to skip. After close−4 and before close+30, when the run's stop comes and execution's units start to exit and restart, in a session on the VM, run this with the time step 3 printed and the close−8, close−6 and close−4 times from the table, all in UTC. The VM's clock is UTC. For each instance it prints three things.
   1. The unit's state, which must be `active`, and its last start, which must come before the write. A unit that stopped or started again after the write counts its 6 minutes afresh, or runs no thread at all, so it may send no line from close−6 to close−4 even where its reads still fail.
   2. Its alarm lines from the write to close−8, at least 1, which shows the count reads the right journal.
   3. Its alarm lines from close−6 to close−4, expected `0`.

   ```bash
   for i in 1 2; do u="ithildin-execution@$i"; echo "== $u"; sudo systemctl show -p ActiveState -p ActiveEnterTimestamp "$u"
     sudo journalctl -u "$u" --since "<YYYY-MM-DD> <write as HH:MM:SS> UTC" --until "<YYYY-MM-DD> <close−8 as HH:MM:SS> UTC" --output short-iso | grep -c 'execution.sync-late'
     sudo journalctl -u "$u" --since "<YYYY-MM-DD> <close−6 as HH:MM:SS> UTC" --until "<YYYY-MM-DD> <close−4 as HH:MM:SS> UTC" --output short-iso | grep -c 'execution.sync-late'; done
   ```

Record with `--drill sync-late --session <YYYY-MM-DD> --outcome held --push arrived` where each instance paged once in step 4's time and step 5 printed, for both instances, `active` with a start before the write, at least 1 line and then `0`. Record `--outcome failed` otherwise, with `--push missing` where no page arrived. The note says when each page came and the three things step 5 printed for each instance. Record from the `main` checkout, as [Record a drill](#record-a-drill) says, then remove the release's worktree.

#### Drill the move flag on shadow

The paper gate needs a flagged move to reach the phone from a running shadow. A real one cannot be waited for, and planting a price would put it where a strategy trades on it. So shadow's data worker reads a blob of the run's own at each decision, `runs/shadow/<run>/drills/move.json`, which only the owner can write. At the one decision it names, data judges one instrument's quote midpoint by the move rule at the blob's multiple instead of the written one, against the same bars, and stores the flag that finds beside the price, with a note that names the blob and says a drill planted it. Every price stays as it arrived, a move flag halts nothing, and no stage but monitoring reads a flag, so the decision trades as it would have, and the session's comparison with its replay still matches. Backtest, paper and live never read the blob. [The move row](halts-and-drills.md#alarms-on-data) says what the page holds, and `tests/test_drill_move.py` runs these steps over a folder store first.

The drill runs from the laptop, in a weekday session, once that session's plan is stored. A blob under `runs/` cannot be rewritten, and only the owner's role may hide one, so it names one decision and ends with it, and a mistaken blob halts each later decision of the run. So step 2 checks the blob before step 3 writes it.

Before step 2, make a worktree at the commit shadow's release was built from, with the three commands given before step 1 of [Drill the late cancel under a pulled switch](#drill-the-late-cancel-under-a-pulled-switch), so step 2's check reads the blob as shadow will. Remove it from the `main` checkout once the drill is over, recorded or not.

1. **Take the decision's time from the plan.** Shadow decides every 20 minutes, from 10:00 to close−20 New York time, and the plan holds each time to the microsecond. The command prints each decision's time and keeps them in a file for step 2's check. Take a decision at least 10 minutes ahead, and copy its time as printed. A time that no decision of the plan names plants nothing and pages nothing, which would read as a failed drill.

   ```bash
   t=$(mktemp); aws s3 cp --profile ithildin-shadow --region us-east-1 s3://ithildin-runtime-shadow/runs/shadow/<YYYY-MM-DD>/plan.json - | jq -r '.decisions[].at' | tee "$t"
   ```

2. **Write the blob in a file and check it.** Name the time from step 1, `GLD`, and the multiple `"0.000001"`, which flags any midpoint that moved at all from the last close. The check runs from the worktree of shadow's release and reads the instruments shadow's strategies read from that release. Copy the command from this page at that commit, because it calls that release's own functions. It prints the drill, or why shadow would refuse the blob, or that no decision of the plan is at its time.

   ```bash
   f=$(mktemp); printf '{"format": 1, "decision_at": "<time from step 1>", "instrument": "GLD", "multiple": "0.000001"}' > "$f"
   uv run --locked python -c 'import sys; from datetime import datetime; from ithildinruntime.data import data_settings; from ithildinruntime.core import read_move_drill; from ithildinruntime.runtime.deployment import environment, what_runs; table = what_runs(environment("shadow")).table(); drill = read_move_drill(open(sys.argv[1], "rb").read(), data_settings(table.strategies).instruments); times = {datetime.fromisoformat(line.strip()) for line in open(sys.argv[2]) if line.strip()}; print(drill if drill.decision_at in times else f"no decision of the plan is at {drill.decision_at}")' "$f" "$t"
   ```

3. **Write the blob before the decision step 1 named.** The write is create-only, so `PreconditionFailed` means the run holds a move drill blob already, the drill stops there, and nothing is recorded.

   ```bash
   aws s3api put-object --profile ithildin-shadow --region us-east-1 --bucket ithildin-runtime-shadow --key runs/shadow/<YYYY-MM-DD>/drills/move.json --body "$f" --if-none-match '*'
   ```

4. **Read the flag in the decision's snapshot** once the decision has run, with the decision's UTC time as `YYYYMMDDTHHMMSSZ`. Expect `inputs` to name the blob's key, and one flag on GLD whose `field` is `midpoint` and whose `note` starts `a drill planted this flag through runs/shadow/<YYYY-MM-DD>/drills/move.json`. A decision whose data stored its snapshot and then halted for another cause, such as a stale quote, still holds the flag. One that halted before data stored a snapshot holds none. Where that halt names no `drills/move.json`, the session is no drill and nothing is recorded. Where it does, the run's bucket did not answer the read of the blob, so record the drill as failed, with the halt's reason in the note.

   ```bash
   aws s3 cp --profile ithildin-shadow --region us-east-1 s3://ithildin-runtime-shadow/runs/shadow/<YYYY-MM-DD>/<decision>/data/snapshot.json - | jq '{inputs: .header.inputs, flags: .body.entries[0].flags.GLD, bid: .body.entries[0].quotes.GLD.bid, ask: .body.entries[0].quotes.GLD.ask, close: .body.entries[0].bars.GLD["1d"][-1].close}'
   ```

   Where GLD's one midpoint flag has a note that does not start that way, the written multiple flagged a real move before the drill could, so the session is no drill and nothing is recorded. Where no flag is there and `bid` or `ask` is null, the decision read no quote of GLD, so the session is no drill and nothing is recorded. Where no flag is there otherwise, compare the midpoint, halfway between `bid` and `ask`, with `close`. A midpoint equal to the last close is no move at any multiple, so the session is no drill and nothing is recorded. Run the drill again in another session. Where they differ and no flag is there, the drill failed.
5. **Expect the page** on the phone soon after the decision, titled `ithildin shadow: monitoring.move`, whose body opens `shadow monitoring: A close, or a quote's midpoint, past the written multiple`. The `MONITORING` line of monitoring's unit in the VM's journal holds the alarm `monitoring.move:GLD:<YYYY-MM-DD>-midpoint-move`, and its reason names GLD's midpoint of that session against the last close and carries the drill's note, which names the drill's multiple. Expect one page only. The page's claim is keyed by the deployment, the instrument, the session, the midpoint and the move rule, so it stands for the whole session, and a real flag on the same quote would page under it. Nothing needs clearing, because the flag halts nothing.

Record with `--drill move-flag --session <YYYY-MM-DD> --outcome held --push arrived` where step 4 found the flag and step 5's page came, and with `--outcome failed` otherwise, with `--push missing` where the page never arrived. The note says what step 4 found and when the page came. Record from the `main` checkout, as [Record a drill](#record-a-drill) says, then remove the release's worktree.

#### Drill the clock's halts on shadow

The tests run the clock's halts with no network. Only a host shows that each container reaches both time servers, and that a real loss of the network or a real step of the clock becomes the halt and the pages the tests expect. So the drill cuts each container off from the time servers, then steps the host's clock, in one session, and watches what pages and what halts. Paper's half runs steps 1 to 6 on paper's VM, on [#514](https://github.com/l3a0/ithildin-runtime/issues/514), and the clock unit's drill, step 7, is shadow's alone. [The time servers](architecture/03-context-and-scope.md#the-time-servers) says how each reading comes about.

The pages of cases B, A and C leave through monitoring's claim under the run, the path [Drill a stored halt](#drill-a-stored-halt) carries, as [Which shadow record carries each page's path](halts-and-drills.md#which-shadow-record-carries-each-pages-path) says. Step 7's pages, from the clock unit's drill, come from the host's handler for a failed unit rather than from monitoring, and paper runs no step 7. So `--push` on the `clock` record says only whether the fault pages of cases B, A and C arrived. On shadow, step 7's pages count toward the record's `--outcome`, beside every other expectation of the drill. The drill still records whether each page came.

Run it in a session on the VM, opened as [Open a session on shadow's VM](#open-a-session-on-shadows-vm) says, on a weekday whose plan is stored, in a session where no other drill acts on the decision. A VM replaced while the blocks or the stepped clock stand takes them with it, so there is nothing to undo, and the drill starts again in a later session, as [When a merge replaces the VM during a drill](#when-a-merge-replaces-the-vm-during-a-drill) says. `uv run --locked --extra ithildin ithildin status --account shadow1`, from the laptop, shows the session's decisions, every 20 minutes to close−20, its last. The steps below give each time relative to close−20, so 15:40 New York time on a full day makes case B's step 15:25. Case B starts after the decision at close−40, so only close−20's decision meets the blocks.

**Table:** The drill's cases, in one shadow session

| Case | When | What it cuts | What it halts |
| --- | --- | --- | --- |
| B | close−35 | Every container's asks to the public server, `time.aws.com.` | Nothing, alone |
| A | close−30 | Every container's asks to the server on the host's own link, `169.254.169.123`, too | The session's last decision, at close−20, in data |
| Revert | Once data's halt is stored | Nothing. It deletes both blocks | Nothing |
| C | Once the readings are clean after the revert, no later than close−10 | The host's clock, stepped 3 seconds fast with chrony stopped | Nothing, because data's halt already stopped the session's last decision |
| The clock unit | After 17:30 New York time | The host's own asks to the link's server, at a start of `ithildin-clock.service` | Nothing, because the session's units have stopped |

Each block is a rule in Docker's `DOCKER-USER` chain, which the traffic of every container passes and the host's own does not, so chrony keeps the clock while the containers lose their servers. No rule names an address of the public server, because AWS moves them. Each block is deleted by its own full rule, never by flushing the chain or by position, because the firewall step's drop that keeps every container from the instance metadata service sits in the same chain, and a flush would hand the VM role's credential to every container. Each block also gets a timer of its own from `systemd-run`, started before the block, which deletes it 25 minutes on, in case the session drops before the revert. Each step that starts a timer, here, in case C, in step 6's hand step back and in the clock unit's drill, expects `systemd-run` to print `Running timer as unit: drill-clock-<case>.timer`, where `<case>` is `b`, `a`, `c` or `host`. Where it refuses because the unit is already loaded, a run earlier on the same boot left it, and the line changed nothing. Clearing a case's units means `sudo systemctl stop drill-clock-<case>.timer` and `sudo systemctl reset-failed drill-clock-<case>.service drill-clock-<case>.timer`, either of which may say a unit is not loaded. Step 6 gives case C's two lines their own rules for a refusal. For a block, delete that case's block by its full rule first, which may say the rule does not exist, so the block is never left without a timer. Then clear the case's units, and run the case's code block again from its first line. For the clock unit that is all of step 7's first block, so chrony restarts with the block in place. Each line checks its chain before it inserts, so a case's block is never added twice. Where the line is refused again, no block of that case is left, because the delete came first. Stop the cases there: run step 5's revert, or step 7's second block for the clock unit, with the expectations each gives, run no later case of the session, and record the drill as failed. Where the refused case was B or A, the clock unit's drill, step 7, still runs on shadow after 17:30. A revert deletes each block before it stops the block's timer, so a dropped session never leaves a block with no timer, and a timer that fires on a block already gone fails and changes nothing. A reboot clears both blocks. Every listing of the chain below expects the metadata drop, `-A DOCKER-USER -d 169.254.169.254/32 -j DROP`. Where a listing no longer shows it, put it back at once with the firewall step's own rule, `sudo iptables -w 30 -I DOCKER-USER 1 -d 169.254.169.254/32 -j DROP`, and record the drill as failed.

1. **Check each container reaches both servers**, once the session's plan is stored and its workers run, and any time before close−35. The workers start once the supervisor writes its release file, and until then `docker ps` lists none of them. So run `test -e /run/ithildin/release/release && echo released || echo 'not yet released'` until it prints `released`, then wait until `sudo docker ps` lists the six data, execution and monitoring containers, since each takes a few seconds to start. After that, a short list is a run that is not clean. Where it has not printed `released`, or the six are not listed, by close−35, the drill's cases stop there, recorded as failed. Where a unit failed, its page names it, and [Read a unit that failed or reached its start limit](#read-a-unit-that-failed-or-reached-its-start-limit) and [What each exit code means](#what-each-exit-code-means) give the step. Where no page came, `sudo systemctl status ithildin-supervisor.service ithildin-forwarder.service ithildin-watchdog.service ithildin-release.path` and `sudo journalctl -u ithildin-start.service --since today --output short-iso` show whether the morning start ran, and which of the four units run. Where the status shows a unit failed, read it as those two sections say. Where, after 09:00 New York time, the journal holds no entry for today and the supervisor is inactive, the morning start never ran, so start nothing else first and run `sudo systemctl start ithildin-start.service`, which starts the run and fails where `ithildin.target` or any service of the run already runs. Where the supervisor runs and the forwarder, the watchdog or the path unit is inactive, the first block of [After the stop timer's 17:30](#after-the-stop-timers-1730) starts all three, changes nothing for one already running, and starts the workers at once where the release file exists. Take nothing after that block inside the session, since the blocks after it stop the run and start it again. On shadow, step 7 still runs after 17:30. Execution records a reading only when it halts on the clock, so a healthy reading of its own is recorded nowhere, and this is the record that its container reaches both servers.

   ```bash
   for c in $(sudo docker ps --format '{{.Names}}' | grep -e '^ithildin-data-' -e '^ithildin-execution-' -e '^ithildin-monitoring-'); do echo "== $c"; sudo docker exec "$c" python -m ithildinruntime.runtime.drill clock --container "$c"; echo "exit $?"; done
   ```

   Expect 6 blocks, two for each of data, execution and monitoring, each ending with `exit 0` and holding two lines starting `held`, one for each server. Each line gives the clock's offset from that server and its error, and expect each offset's size, plus its error, within 0.25 seconds, the near bound, while chrony keeps the clock. A line starting `FAILED` names why that server gave no answer. A run is clean where it shows 6 blocks, each holding two lines starting `held` and none starting `FAILED` or `unrun`, and each offset's size, plus its error, is within 0.25 seconds. One failed ask can be a dropped reply, so where a run is not clean, run the loop again 20 seconds on. Where the second run is still not clean, as when a server fails again, a container is missing or the clock is already off, the drill's cases stop there, recorded as failed. Where a server failed again or an offset's size, plus its error, is past 1 second, the session's next decision may halt on the clock and page, as [What to do about a halt on the clock](#what-to-do-about-a-halt-on-the-clock) says. Between 0.25 and 1 second of that sum, monitoring sends the near page, which halts nothing, and its row in [Alarms of monitoring](halts-and-drills.md#alarms-of-monitoring) gives the reads to make. On shadow, step 7 still runs after 17:30.
2. **Case B, at close−35.** Cut every container off from the public server, by dropping its asks to every address but the link's server, once the timer that deletes the block has started. Then list the chain, and expect the block's line, `-A DOCKER-USER ! -d 169.254.169.123/32 -p udp -m udp --dport 123 -j DROP`, and the metadata drop, `-A DOCKER-USER -d 169.254.169.254/32 -j DROP`.

   ```bash
   sudo systemd-run --on-active=25min --unit drill-clock-b /usr/sbin/iptables -w 30 -D DOCKER-USER -p udp --dport 123 ! -d 169.254.169.123 -j DROP && { sudo iptables -w 30 -C DOCKER-USER -p udp --dport 123 ! -d 169.254.169.123 -j DROP 2>/dev/null || sudo iptables -w 30 -I DOCKER-USER -p udp --dport 123 ! -d 169.254.169.123 -j DROP; }
   sudo iptables -S DOCKER-USER
   ```

   Expect two pages within about 300 seconds, titled `ithildin shadow: monitoring.clock-near` and then `ithildin shadow: monitoring.clock`. A page names no server, so read each alarm's `MONITORING` line in monitoring's unit's journal, which names `monitoring.clock-near:time.aws.com.:age` and then `monitoring.clock:time.aws.com.:age`. Each reason names the server's last answer as older than 150 and then 300 seconds, and the failed ask, `no reply came in time`. The near alarm's reason says nothing halts yet. The public server is asked every 64 seconds and monitoring reads the clock every 10, so the near page comes between about 86 and 160 seconds after the block, and the fault page about 150 seconds after the near page. No `MONITORING` line of an alarm names `169.254.169.123`, because that server stays fresh.
3. **Case A, at close−30.** Start its timer, then cut the link's server too. Then list the chain, and expect the new line, `-A DOCKER-USER -d 169.254.169.123/32 -p udp -m udp --dport 123 -j DROP`, above case B's.

   ```bash
   sudo systemd-run --on-active=25min --unit drill-clock-a /usr/sbin/iptables -w 30 -D DOCKER-USER -p udp --dport 123 -d 169.254.169.123 -j DROP && { sudo iptables -w 30 -C DOCKER-USER -p udp --dport 123 -d 169.254.169.123 -j DROP 2>/dev/null || sudo iptables -w 30 -I DOCKER-USER -p udp --dport 123 -d 169.254.169.123 -j DROP; }
   sudo iptables -S DOCKER-USER
   ```

   Run step 1's loop again, and expect 6 blocks each ending with `exit 1`, each with two lines starting `FAILED` that read `no reply came in time`. That shows both blocks reach every container. Then expect the same two pages for the link's server within about 300 seconds, titled `ithildin shadow: monitoring.clock-near` and `ithildin shadow: monitoring.clock`, whose `MONITORING` lines name `monitoring.clock-near:169.254.169.123:age` and `monitoring.clock:169.254.169.123:age`.
4. **Expect data's halt at close−20.** Soon after it, expect the page titled `ithildin shadow: monitoring.halt`, whose body opens `shadow monitoring: A stage stored a halt that names no earlier one`. Its reason, on the `MONITORING` line of monitoring's unit in the VM's journal, opens `data stored a halt at the decision of <time>Z:` and names each time server's last answer as older than the bound of 300 seconds. `uv run --locked --extra ithildin ithildin status --account shadow1` shows data halted and the stages after it halted on data's result, execution's send among them. Data stores its snapshot before it judges the clock, so the snapshot holds the reading it halted on. Read it from the laptop, with the decision's UTC time as `YYYYMMDDTHHMMSSZ`, and expect each server's `failed` to read `no reply came in time` and its `age_us` to be past 300000000.

   ```bash
   aws s3 cp --profile ithildin-shadow --region us-east-1 s3://ithildin-runtime-shadow/runs/shadow/<YYYY-MM-DD>/<decision>/data/snapshot.json - | jq '.body.entries[0].clock'
   ```

   Other pages a halted decision brings, which step 3 of [Drill a stored halt](#drill-a-stored-halt) lists, may come too and need no action. A halt on the clock stops its own decision alone and needs no clear, as [What to do about a halt on the clock](#what-to-do-about-a-halt-on-the-clock) says. A replay of the decision judges the reading the snapshot holds, so it halts the same way and the comparison with the replay finds no difference.
5. **Revert, once data's halt is stored.** Delete each block by its full rule, then stop both timers, and list the chain. Where a delete says the rule does not exist, its timer already deleted it, and that timer's stop changes nothing. Expect no line naming `--dport 123`, and the metadata drop still there. Where one remains, delete it by its full rule and list the chain again.

   ```bash
   sudo iptables -w 30 -D DOCKER-USER -p udp --dport 123 -d 169.254.169.123 -j DROP
   sudo iptables -w 30 -D DOCKER-USER -p udp --dport 123 ! -d 169.254.169.123 -j DROP
   sudo systemctl stop drill-clock-a.timer drill-clock-b.timer
   sudo iptables -S DOCKER-USER
   ```

   Then read monitoring's `CLOCK` lines, one every 10 seconds from each of the two monitoring containers, from the time of the deletes, one container at a time, because each writes lines of one form and both share each page. Expect from each a line where both servers' `failed` reads `None` within 128 seconds of the deletes, two of the public server's 64-second intervals, and expect each container's newest line clean. A single failed line after a clean one is a dropped ask, which pages nothing, so where the newest line is failed, read again 20 seconds on and expect it clean. Where the readings are not clean by close−10, skip case C, record the drill as failed, and on shadow go on to step 7 after 17:30. A failed ask is asked again after 2 seconds and then each time twice as long, so the link's server answers within about 17 seconds.

   ```bash
   for i in 1 2; do echo "== monitoring $i"; sudo journalctl -u "ithildin-monitoring@$i" --since "<UTC time of the deletes>" --output short-iso | grep ' CLOCK {' | sed 's/^.* CLOCK //' | python3 -c 'import json, sys; [print(r["read_at"], [[a["server"], a["age_us"], a["offset_us"], a["error_us"], a["failed"]] for a in r.get("answers") or []]) for r in map(json.loads, sys.stdin)]'; done
   ```

6. **Case C, once step 5's readings are clean, and no later than close−10.** Data's halt has already stopped the session's last decision, and no decision follows it, so a step of the clock halts nothing. Monitoring's watch still reads the clock, because its loop runs until the run's stop is stored after the close, and the stop ends it. Start a timer that starts chrony again 10 minutes on, in case the session drops, so the clock is back before the session's units stop. Then stop chrony and step the clock 3 seconds fast. Three seconds is past the bound of 1 second, and short of the 5 seconds a handler must wait past the account's lease before it takes the lease over, so even a second host beside this one could not take the lease early. First run step 1's loop, and run it again 20 seconds on where the run is not clean, as step 1 defines a clean run. Run case C's line only where the last run is clean. A server that stays silent could bring no offset page. An earlier run whose chrony found no source can leave the clock 3 seconds fast, and a second step would put it 6 seconds fast, past that margin. Otherwise skip case C, and on shadow go on to step 7 after 17:30. Where `systemd-run` refuses, clear case C's units and run the line again at once, still no later than close−10, since the refused line stepped no clock. Where it is refused again, skip case C the same way. Every skip in this step, of case C or of the hand step back, records the drill as failed, starts chrony with `sudo systemctl start chrony.service`, which changes nothing where it already runs, and stops any timer still waiting with `sudo systemctl stop drill-clock-c.timer`, which may say the unit is not loaded. Where an offset's size, plus its error, stays past 1 second, the offset pages come again in the new hour until the run's stop ends monitoring's watch, and the next session's decision halts on it in data, as [What to do about a halt on the clock](#what-to-do-about-a-halt-on-the-clock) says. The read after the close judges no reading of the clock, so it halts on nothing here.

   ```bash
   sudo systemd-run --on-active=10min --unit drill-clock-c /usr/bin/systemctl start chrony.service && sudo systemctl stop chrony.service && sudo date -s '+3 seconds'
   ```

   Expect, within about 10 seconds, a page for each server, each titled `ithildin shadow: monitoring.clock`. Their `MONITORING` lines in monitoring's unit's journal name `monitoring.clock:169.254.169.123:offset` and `monitoring.clock:time.aws.com.:offset`, each with a reason naming the clock about 3 seconds `fast against` that server. Monitoring sends each server's page once in each clock hour, so where an earlier run in the same hour brought them, judge by those. Then start chrony again. Its `makestep 1 3` steps a clock more than a second off in its first three updates after a start, so it steps the clock back. `chronyc waitsync` waits up to a minute for chrony to choose its source. Expect `chronyc -n tracking` to show a reference of `169.254.169.123` within about a minute, and step 5's read of `CLOCK` lines, from the time of the start, to show the size of both servers' `offset_us`, plus its `error_us`, back within 250000 within 128 seconds. Stop the timer once chrony runs, so it does not fire later. Where `waitsync` gives up with no source, record the drill as failed. Stop chrony under a new timer, with `sudo systemd-run --on-active=10min --unit drill-clock-c /usr/bin/systemctl start chrony.service && sudo systemctl stop chrony.service`, so nothing else steps the clock between the reading and the step, and a dropped session still gets chrony back. The second block's stop of the first timer frees its name. Where `systemd-run` refuses all the same, clear case C's units and run this line again at once, since it steps no clock. Where it is refused again, chrony still runs and nothing was stopped, so step no clock by hand, skip the hand step back as above, and say so in the drill's note. Otherwise run step 1's loop. Step the clock back by hand with `sudo date -s '-3 seconds'` only where at least one server answered and every server that answered shows the clock about `+3.000000` seconds off it. Then start chrony with `sudo systemctl start chrony.service`, stop the new timer with `sudo systemctl stop drill-clock-c.timer`, and wait with `chronyc waitsync 12 0 0 5`, noting in the drill's note where it gives up again. Run step 1's loop again, expecting each offset's size, plus its error, within 0.25 seconds. Where it is not, say so in the drill's note. An offset's size, plus its error, past 1 second, or a `FAILED` line for the same server across 300 seconds of reruns, means the next decision halts on the clock and pages, and [What to do about a halt on the clock](#what-to-do-about-a-halt-on-the-clock) says what to do. Between 0.25 and 1 second of that sum, monitoring sends a near page and nothing halts, and its row in [Alarms of monitoring](halts-and-drills.md#alarms-of-monitoring) gives the reads to make.

   ```bash
   sudo systemctl start chrony.service
   sudo systemctl stop drill-clock-c.timer
   chronyc waitsync 12 0 0 5; chronyc -n tracking
   ```

7. **The clock unit's drill, after 17:30 New York time**, once the stop timer has stopped the session's units. It shows that a VM whose chrony cannot reach the link's server pages and stays out of service. Start a timer that deletes the block 25 minutes on, in case the session drops, then drop the host's own asks to the link's server, and list the chain. Expect the block's line, `-A OUTPUT -d 169.254.169.123/32 -p udp -m udp --dport 123 -j DROP`, and the firewall step's rule that keeps the instance metadata service to root, a line holding `-d 169.254.169.254/32 -m owner ! --uid-owner 0 -j REJECT`. Where that rule is missing, put it back at once with `sudo iptables -w 30 -I OUTPUT 1 -d 169.254.169.254/32 -m owner ! --uid-owner 0 -j REJECT`, and record the drill as failed. Then restart chrony, and stop the clock unit, which stops the hook with it. Then start the hook, which runs the clock step again before it.

   ```bash
   sudo systemd-run --on-active=25min --unit drill-clock-host /usr/sbin/iptables -w 30 -D OUTPUT -d 169.254.169.123 -p udp --dport 123 -j DROP && { sudo iptables -w 30 -C OUTPUT -d 169.254.169.123 -p udp --dport 123 -j DROP 2>/dev/null || sudo iptables -w 30 -I OUTPUT -d 169.254.169.123 -p udp --dport 123 -j DROP; }
   sudo iptables -S OUTPUT
   sudo systemctl restart chrony.service
   sudo systemctl stop ithildin-clock.service
   sudo systemctl start ithildin-hook.service
   ```

   Expect, within 430 seconds, the clock unit's page naming `its reference is none`, then the hook's page for the dependency that failed, titled `ithildin shadow: ithildin-hook.service did not start and stays down`, which names `ithildin-clock.service` as the unit it requires that failed. That failure is what holds a new VM out of service. Then delete only that rule, never by flushing the chain or by position, because the firewall step's rule that keeps the instance metadata service to root sits in the same chain, and then stop its timer. List the chain and expect that rule still there, put back as above where it is not. Restart chrony, clear the clock unit's failure and restart the hook, as the clock unit's page says, and expect both units active.

   ```bash
   sudo iptables -w 30 -D OUTPUT -d 169.254.169.123 -p udp --dport 123 -j DROP
   sudo systemctl stop drill-clock-host.timer
   sudo iptables -S OUTPUT
   sudo systemctl restart chrony.service
   sudo systemctl reset-failed ithildin-clock.service
   sudo systemctl restart ithildin-hook.service
   systemctl is-active ithildin-clock.service ithildin-hook.service
   ```

8. **Report the clock on shadow.** The rate of a false halt, which costs a decision its exits too, is not known until shadow has measured how often each server fails. So read each server's asks, its failed asks, its oldest answer and its largest offset, in microseconds, for each day the VM in service holds `CLOCK` lines of, where `none` means the server never answered that day, and post the table on [#166](https://github.com/l3a0/ithildin-runtime/issues/166) with the drill's day marked. The counts start again with each container, so a day's count is the largest any one monitoring container reached.

   ```bash
   sudo journalctl --output short-iso | grep ' CLOCK {' | sed 's/^.* CLOCK //' | python3 -c 'import json, sys
   rows = {}
   most = lambda x, y: y if x is None else x if y is None else max(x, y)
   for r in map(json.loads, sys.stdin):
       for a in r.get("answers") or []:
           key = (r["read_at"][:10], a["server"])
           offset = a.get("offset_us")
           got = [a.get("asks") or 0, a.get("failures") or 0, a.get("age_us"), None if offset is None else abs(offset)]
           rows[key] = [most(x, y) for x, y in zip(rows.get(key, got), got)]
   for key in sorted(rows):
       print(*key, *("none" if v is None else v for v in rows[key]), sep="\t")'
   ```

Record two drills from the `main` checkout on the laptop, as [Record a drill](#record-a-drill) says, both with that session's date. Record `clock-near` once step 6 is done or skipped, or once the cases have stopped, and `clock` once the session's units have stopped and step 7, where it runs, is done.

1. `--drill clock --session <YYYY-MM-DD> --outcome held --push arrived` where every expectation of steps 1 to 7 held on shadow, or of steps 1 to 6 on paper, whose record [#514](https://github.com/l3a0/ithildin-runtime/issues/514) gives: each container reached both servers, each fault page came, data's halt named both servers with the reading in its snapshot, the readings came back clean after the revert and after case C, and, on shadow, the clock unit paged and came back. Record `--outcome failed` otherwise, and say which expectation did not hold. Record `--push arrived` only where at least one of cases B, A and C ran and every fault page of those that ran came, and `--push missing` otherwise, with the note saying where none ran.
2. `--drill clock-near --session <YYYY-MM-DD> --outcome held --push arrived` where both near pages of steps 2 and 3 came before their fault pages. No decision runs between a near page and its fault page, so the drill cannot show that nothing halts on one. `tests/test_clock.py`'s `test_5_each_bound_for_each_server` holds that instead, since a reading short of the bound faults nothing. Record `--outcome failed` otherwise, with `--push arrived` where at least one of cases B and A ran and the near page of each that ran came, and `--push missing` otherwise.

A note cannot name the public server by its host name, because the command refuses a note holding what has the form of an address. Call it the public server, and the other the link's server.

#### Drill the day order's window on shadow

The outcome match halts a strategy whose day order has not ended 5 minutes after its window starts, and the paper gate needs that page seen on a phone from a running shadow. The window starts at the later of the decision's last acknowledgement and the time the store stored the decision's send result, as [When a request leaves flight](architecture/06-runtime.md#when-a-request-leaves-flight) says. A dropped fill cannot be waited for, so the drill rests one market order unfilled. Shadow's simulated broker reads `fill_none` for that order from the run's faults blob at each build, takes the order and never fills it, so no read of the fills journals a fill and the match halts the strategy once the window runs out. [The outcome match's row](halts-and-drills.md#alarms-on-strategy-samples) says what the page holds, and `test_the_window_drill_pages_once_the_rested_orders_window_runs_out` in `tests/test_drill_faults.py` runs these steps in a backtest.

The drill needs a decision that sends a market order for the day. Shadow's drill strategy `drill_rest` decides every 20 minutes from 10:00 New York time, and each decision before close−20 sends one.

The drill runs from the laptop, in a weekday session, and halts `drill_rest` for the rest of that session. It rests the order of the decision at close−40, the session's last market order for the day, because the rested order is still open at every later decision. The send stage halts a decision where a strategy has an open order in an instrument and its target needs another quantity, even with the strategy halted, and that halt pages. The target alternates, so a decision drilled earlier would page again at every second decision after it. At close−40 the only later decision is close−20's, which halts and pages once, as step 5 says. The rested order expires unfilled at the close, so the book stays where it was. A run's faults blob is written once, so the drill runs in a session where no other drill writes one, such as [the late cancel's drill](#drill-the-late-cancel-under-a-pulled-switch).

Before step 2, make a worktree at the commit shadow's release was built from, with the three commands given before step 1 of [Drill the late cancel under a pulled switch](#drill-the-late-cancel-under-a-pulled-switch), so step 2's check reads the blob as shadow will. Remove it from the `main` checkout once the drill is over, recorded or not.

1. **Take the decision at close−40.** Print the plan's decision times, and take the one before the last, at least 10 minutes before it runs, so the blob lands before that decision builds its broker. In December that is 20:20 UTC on a full day and 17:20 UTC on a half day. Start no drill while `ithildin status --account shadow1` shows a halt of `drill_rest`, because the drill's page would then be one of several. The order the drill rests is the decision's first, `ith-drill_rest-<decision>-01`, with the decision's UTC time as `YYYYMMDDTHHMMSSZ`.

   ```bash
   aws s3 cp --profile ithildin-shadow --region us-east-1 s3://ithildin-runtime-shadow/runs/shadow/<YYYY-MM-DD>/plan.json - | jq -r '.decisions[].at'
   ```

2. **Write the fault in a file and check it.** Run the check from the worktree of shadow's release. It prints the fault, or why shadow would refuse the blob. A refusal that says the format is 2 where the release reads only 1 means the release predates this drill, so stop.

   ```bash
   f=$(mktemp); printf '{"format": 2, "orders": {"ith-drill_rest-<decision>-01": "fill_none"}}' > "$f"
   uv run --locked python -c 'import sys; from ithildinruntime.execution.brokers.faults import read_drill; print(read_drill(open(sys.argv[1], "rb").read()))' "$f"
   ```

3. **Write the blob before the decision.** The write is create-only, so `PreconditionFailed` means the run holds a faults blob already, the drill stops there, and nothing is recorded.

   ```bash
   aws s3api put-object --profile ithildin-shadow --region us-east-1 --bucket ithildin-runtime-shadow --key runs/shadow/<YYYY-MM-DD>/drills/faults.json --body "$f" --if-none-match '*'
   ```

4. **Read when the window started**, once the decision has run. Expect the send stage's outcome to show the order `Acknowledged`. None means the decision sent no order, so nothing rests, the session is no drill, and nothing is recorded. Then read when the store stored the send result. The window starts at that time or at the order's acknowledgement, whichever is later, and step 5's reason names both ends of the window the match used.

   ```bash
   aws s3 cp --profile ithildin-shadow --region us-east-1 s3://ithildin-runtime-shadow/runs/shadow/<YYYY-MM-DD>/<decision>/execution/send/outcome.json - | jq -r '.body.entries[0].orders[] | select(.state == "Acknowledged") | .client_order_id'
   aws s3api head-object --profile ithildin-shadow --region us-east-1 --bucket ithildin-runtime-shadow --key runs/shadow/<YYYY-MM-DD>/<decision>/execution/send/result.json --query LastModified --output text
   ```

5. **Expect the page** within the supervisor's 10-second tick after 5 minutes past that time, and none before it. Its body opens `shadow supervisor: A strategy's outcome match found a dropped or duplicated outcome`, then gives the step for a held strategy's working orders. It names no strategy, order or decision, since a page leaves the platform for a third-party channel. The `ALARM` line of the supervisor's unit in the VM's journal holds its reason, which says the outcome match found no recorded outcome for `drill_rest`'s request, and names the decision, that an order of `drill_rest` the decision entry planned "is Acknowledged", and the window's start and end in UTC. `ithildin halt explain --account shadow1` shows one halt of `drill_rest` with the cause `outcome_match`, whose reason names the order's client order id, and lists the journal's book. Expect a second page at close−20, the stored halt of that decision's send stage, whose reason says `drill_rest` has an open order in GLD and needs -1 more on a full day, where the rested order is a buy, or 1 more on a half day, where it is a sale. That decision sends nothing, and its halt ends with it, so nothing needs clearing, though the page names who clears. `uv run --locked --extra ithildin ithildin halt explain --account shadow1 shadow/<YYYY-MM-DD>/<close−20 decision as YYYYMMDDTHHMMSSZ>/execution/send` shows the halt and says it ends with its decision. Any other page before the close is not the drill's, so read it before recording.
6. **Clear the halt after the close and before the next session's first decision.** The simulated broker expires the rested order at the close, and the next read of the account journals that, so the strategy's next decision starts from a book with no order working.

   ```bash
   uv run --locked --extra ithildin ithildin halt explain --account shadow1
   uv run --locked --extra ithildin ithildin halt clear --account shadow1 <haltid> --reason "drill of the day order's window"
   ```

Record with `--drill outcome-window --session <YYYY-MM-DD> --outcome held --push arrived` where step 5's page came after the window's end and not before, and the window it names starts no earlier than step 4's `LastModified`, and with `--outcome failed` otherwise, with `--push missing` where that page never arrived. The note says when the result was stored, the window the page named, when that page came, and when close−20's page came or that it did not. A close−20 page that never came, or came after the close, is a fault of the stored halt's page and not of this record, so file it as an issue of its own, with a milestone and a label, naming the row `A stage stored a halt that names no earlier one`. The record covers the day order's window alone, and the paper steps in the outcome match's row still stand. Record from the `main` checkout, as [Record a drill](#record-a-drill) says, then remove the release's worktree.

#### Drill a claim with no runner on shadow

A send stage whose host handed in no well formed fact of its runner writes its claim with no runner, and pages, as [the row on a claim that names no runner](halts-and-drills.md#alarms-on-the-order-path) says. The paper gate needs that page seen on a phone from a running worker. The drill takes the VM's id away from execution@1 by moving the file the host reads it from, restarts execution@1 so it starts with no VM, and puts the file back at once. The container keeps the VM it started with, so only that start of execution@1 lacks it, and any later start of either instance carries it again. Execution@1 alarms at each send event it handles, before it writes its claim, whether or not the claim lands, and the decision sends as usual, so the comparison with the replay finds no difference. `test_a_runner_missing_a_fact_claims_with_no_runner_and_alarms_naming_the_fact` in `tests/test_send_claim_wait.py` runs the send stage this way.

The drill runs in a session on shadow's VM, opened as [Open a session on shadow's VM](#open-a-session-on-shadows-vm) says, with reads from the laptop. It restarts execution@1 twice, each time between two decisions, once the earlier one's send result is stored and at least 5 minutes before the next, which `uv run --locked --extra ithildin ithildin status --account shadow1` shows. A restart lets a send in progress finish and store its result, so the timing only keeps each restart clear of a decision. A VM replaced before the last step carries its own id on both instances and never saw the moved file, so start again from step 1 as [When a merge replaces the VM during a drill](#when-a-merge-replaces-the-vm-during-a-drill) says, where close−45 still leaves time.

Shadow decides every 20 minutes from 10:00 New York time, and either instance may handle a decision's send, so the page may take a few decisions. Start in the morning. Execution@1 with no VM can never read a claim's runner as gone, so where both run in one session, finish this drill by close−45, before [the long wait's drill](#drill-the-long-wait-on-a-claim-on-shadow) reads the instances.

One failure costs more. Execution@1 with no VM reads every claim's runner as alive, its own earlier start's included. So until step 4, a claim whose runner dies before it stores a result holds its decision until the 17:30 stop, whichever instance handles the event again. The run stalls, and the next session's start holds every strategy until a person clears the hold. Record the run as failed then, and tell the owner.

1. **Take the VM's id away and restart execution@1.** The `&&` restarts only once the move has landed. Keep the time the last command prints for step 3.

   ```bash
   sudo mv /run/ithildin/host/instance /run/ithildin/host/instance.drill && sudo systemctl restart ithildin-execution@1 && date -u +%T
   ```

   Then expect the container to carry an empty VM. The check prints `ITHILDIN_VM=` alone. The container takes a few seconds to start, so run it again until it prints. Where the restart prints no time, or the check has not printed within 2 minutes, do step 2 at once, go on to step 4, and record the drill as failed.

   ```bash
   sudo docker inspect ithildin-execution-1 --format '{{range .Config.Env}}{{println .}}{{end}}' | grep -x 'ITHILDIN_VM='
   ```

2. **Put the file back at once**, once the check has printed, so no later start of either instance starts with no VM. Expect `back`.

   ```bash
   sudo mv /run/ithildin/host/instance.drill /run/ithildin/host/instance && sudo test -s /run/ithildin/host/instance && echo back
   ```

3. **Expect the page** at the first send event execution@1 handles, titled `ithildin shadow: execution.claim-no-runner`. Its body opens `shadow execution: The send stage's claim names no runner`. The `ALARM` line of execution@1's journal holds its reason, which opens with the claim's key and says it `is claimed with no runner, since the host handed in no well formed vm. Another instance reads the claim's runner as alive and waits`. The reason names the fact, never its value. Where a decision's send result is stored and no page came, execution@2 handled it, so wait for the next. Count the alarm lines in execution@1's journal from step 1's time, with the session's date. Expect at least 1 once the page has come. Where no page has come by the send result of the decision at close−60, go on to step 4 all the same, and record the drill as failed.

   ```bash
   sudo journalctl -u ithildin-execution@1 --since "<YYYY-MM-DD> <step 1's time> UTC" --output short-iso | grep -c 'execution.claim-no-runner'
   ```

4. **Restart execution@1 with its VM**, once the paged decision's send result is stored and at least 5 minutes before the next decision. Then expect `1` and `1` from the check, which counts each container's VM without printing it. Run it again until the container has started. Where execution@2 prints `0`, it started again before step 2, so restart it too, between two decisions as above.

   ```bash
   sudo systemctl restart ithildin-execution@1
   for i in 1 2; do sudo docker inspect ithildin-execution-$i --format '{{range .Config.Env}}{{println .}}{{end}}' | grep -c -E '^ITHILDIN_VM=i-[0-9a-f]+$'; done
   ```

Record with `--drill claim-no-runner --session <YYYY-MM-DD> --outcome held --push arrived` where step 1's check printed an empty VM, step 2 printed `back`, step 3's page came with those words and its count was at least 1, and step 4's check printed `1` twice. Record with `--outcome failed` otherwise, with `--push missing` where no page came. The note says which decision paged and when, and names no instance id. Record from the `main` checkout, as [Record a drill](#record-a-drill) says.

#### Drill the long wait on a claim on shadow

A send stage that finds a claim whose runner reads as alive waits for that runner's send result, and pages once it has waited 70 seconds, as [the row on the long wait](halts-and-drills.md#alarms-on-the-order-path) says. The paper gate needs that page seen on a phone from a running worker. Nothing on shadow makes a real send last that long, so the drill plants a claim on the session's last decision, at close−20, before its send stage runs. The claim names execution@2's own container and its current start, on this VM and this boot.

1. **Execution@2 reads it as alive**, because it names its own container and start. A claim from another start of the same container would read as gone.
2. **Execution@1 reads it as alive too**, because no stop record names that start.

So whichever instance handles the send event waits on it, and nothing sends. The drill then follows the page's own steps.

1. **Pull the switch under `claim-wait`**, so the account sends no new order while the wait stands.
2. **Restart execution@2, the claim's runner.** Its stop record ends execution@1's wait. Where execution@2 was the one waiting, its stop hands the event back, and the instance that handles it again reads the claim's start as gone. Either way the send stage takes the decision over, sends nothing, and stores a halt as its result, which monitoring pages.

The comparison with the replay reads the takeover's halt as shadow's own stop at the send stage, because the send stage claims before it reads the broker, so the call that takes the stage over halts having read nothing, as [Where shadow's send stage stopped before the broker answered it](architecture/06-runtime.md#where-shadows-send-stage-stopped-before-the-broker-answered-it) says. Step 7's pull explains that stop only while it stands, which means nobody clears it before the session's close, since close−20 is the session's last decision. Then the decision reads as `explained`, and the drill holds no digest from paper. Each run of the comparison reads the journal once, right after close−20's send result is stored. A pull cleared before that read leaves the decision `differs`, which pages and holds the digest. A clear between that read and the close is one the comparison never sees, so the drill's result would rest on when the comparison read rather than on the rule. So step 10 clears the switch only once the session has closed and close−20's send result is stored. `test_4_a_send_stage_taken_over_before_any_broker_read_reads_as_shadows_stop` and `test_4_a_pull_cleared_before_the_comparison_explains_no_takeover` in `tests/test_replay.py` hold both readings.

A claim naming any other container never reads as gone unless the VM is replaced, because each execution container reads only the stop records of execution@1 and execution@2. Its wait would last until the 17:30 stop with no result stored, so the run would stall and the next session's start would hold every strategy. `test_the_runbooks_planted_claim_reads_as_alive_until_its_runner_restarts` in `tests/test_runner.py` builds the claim with step 4's command and holds both readings.

The drill holds the decision's one order, the market-on-close order of `drill_rest`, so the book keeps the share it held and the next session trades again from its first or second decision, as with [the stored halt's drill](#drill-a-stored-halt). The claim stays in the bucket with the run's other records, and the next session is a run of its own, so it leaves nothing for a later decision. Run it in a weekday session where no other drill acts on close−20's decision, the kill switch stands clear, and `ithildin status --account shadow1` shows no halt.

One failure ends the drill early. Where execution@2 starts again between step 3's read and the send stage's claim, its new start reads the claim as gone at once, so the decision halts with no long-wait page. Step 5's check catches it. Make no pull then, since no wait stands, then record the run as failed and tell the owner.

A merge may replace shadow's VM while the drill runs, and nobody holds a merge for it. What to do depends on when the new VM came.

1. **Before step 5 plants the claim.** Where close−21 has not passed, open a session on the new VM and start again from step 1. The values step 3 read belong to the old VM, so read them again. Where close−21 has passed, stop. Nothing is planted, so there is nothing to undo, and the drill runs in another session.
2. **After step 5 and before step 8's restart.** The claim names the old VM, so execution on the new one waits on it until the Auto Scaling group has ended the old VM, then takes the decision over, sends nothing and stores its halt. No restart is needed, so skip step 8. Where step 6's page came, do steps 7, 9 and 10. Where it did not, make no pull, and the paragraph below on close−15 does not apply. Either way record the drill as failed, with a note that a merge replaced the VM, because step 8's restart ended no wait and the takeover halted the decision. Clear each halt `ithildin status` lists for that decision, and run the drill again in another session.
3. **After step 8's restart.** Go on with steps 9 and 10, and record the run by what they show.

Where no pull was made, nothing on record explains the takeover's halt to the session's comparison with its replay. So [`monitoring.replay-differs`](halts-and-drills.md#alarms-on-strategy-samples) pages, which is expected here, and the session holds its release from paper, as that alarm's row says.

A wait on the planted claim leaves close−20's send result unstored, and only execution@2's restart, or a replacement of the VM, ends it before the 17:30 stop. So where step 6's page has not come by close−15, read whether that result is stored, with step 2's command and close−20's time. A read that errors, such as on an expired login, is neither answer, so log in again and read again.

1. **Not stored.** A claim of this drill may hold the decision, or the decision's own send may still be running. Do steps 7, 8 and 10 all the same, and record the run as failed. The pull may then cancel that send's market-on-close order, which is the order the drill gives up anyway. A wait left standing would stall the run, and the next session's start would hold every strategy until a person clears the hold.
2. **Stored.** No wait stands, so make no pull, and record the run as failed.

**Table:** The long wait's times in December

| When | Full day | Half day, such as 24 December | What happens |
| --- | --- | --- | --- |
| close−45 | 20:15 UTC | 17:15 UTC | Both instances carry their VM again, where the claim with no runner was drilled that session |
| close−40 | 20:20 UTC | 17:20 UTC | The decision before the last, whose send result must be stored before the claim is planted |
| close−25 | 20:35 UTC | 17:35 UTC | Read execution@2's start and plant the claim, from here until close−21 |
| close−20 | 20:40 UTC | 17:40 UTC | The session's last decision, whose send stage meets the claim |
| close−18 | 20:42 UTC | 17:42 UTC | About when the long wait's page comes |
| close−15 | 20:45 UTC | 17:45 UTC | Where no page has come, read whether close−20's send result is stored |
| close | 21:00 UTC | 18:00 UTC | The session closes, after which step 10 clears the switch once close−20's send result is stored |
| restart + 30 minutes | about 21:12 UTC | about 18:12 UTC | Step 9's comparison result has usually come by now |
| close + 60 minutes | 22:00 UTC | 19:00 UTC | Where step 9's result has not come, the run has failed |

From New York's change of clocks in March to the one in November, each time is an hour earlier in UTC.

Before close−25, make a worktree of the commit shadow's release was built from, with the three commands given before step 1 of [Drill the late cancel under a pulled switch](#drill-the-late-cancel-under-a-pulled-switch), so step 4 builds the claim as shadow reads it. However the drill ends, remove the worktree from the `main` checkout once it is over.

1. **Check both instances carry every fact of their runner**, in the session on the VM. For each instance the check prints a count of the four facts, without their values. Expect `4` and `4`. Where either prints less, a restart under way or a moved instance file is the likely cause, and the session is no drill.

   ```bash
   for i in 1 2; do sudo docker inspect ithildin-execution-$i --format '{{range .Config.Env}}{{println .}}{{end}}' | grep -c -E '^(ITHILDIN_VM=i-[0-9a-f]+|ITHILDIN_CONTAINER=ithildin-execution-[12]|INVOCATION_ID=[0-9a-f]{32}|ITHILDIN_RESTARTS=[0-9]+)$'; done
   ```

2. **Wait for close−40's send result**, with the session's New York date and the decision's UTC time as `YYYYMMDDTHHMMSSZ`. Expect this to print the result's key.

   ```bash
   aws s3 ls --profile ithildin-shadow --region us-east-1 s3://ithildin-runtime-shadow/runs/shadow/<YYYY-MM-DD>/<close−40 decision>/execution/send/result.json
   ```

3. **Read execution@2's start and this boot at close−25**, in the session on the VM. These are the values execution@2's own process holds. The command prints the VM, the boot id, the invocation and the restart count, one to a line, then an 8-character fingerprint of all four. They name the VM and its boot, so keep them out of every note, issue and message.

   ```bash
   e=$(sudo docker inspect ithildin-execution-2 --format '{{range .Config.Env}}{{println .}}{{end}}'); v() { printf '%s\n' "$e" | sed -n "s/^$1=//p"; }; set -- "$(v ITHILDIN_VM)" "$(cat /proc/sys/kernel/random/boot_id)" "$(v INVOCATION_ID)" "$(v ITHILDIN_RESTARTS)"; printf '%s\n' "$@"; printf '%s %s %s %s' "$@" | sha256sum | cut -c1-8
   ```

4. **Build the claim and check it**, on the laptop from the worktree of shadow's release, with step 3's values. The command draws a random token and handler, writes the claim to a file, and reads it back as the send stage does. Expect `True ithildin-execution-2` and the fingerprint step 3 printed. `False` means a value was mistyped, so the claim would name no runner. A different fingerprint means a value was copied wrong, so the claim would name a runner no restart ends, and the run would stall. Either way, build it again rather than plant it.

   ```bash
   f=$(mktemp); uv run --locked python -c 'import hashlib, secrets, sys; from ithildinruntime.core import encode; from ithildinruntime.execution.runner import Runner, claim_of, read_claim; path, vm, boot, invocation, restarts = sys.argv[1:]; claim = claim_of(secrets.token_hex(16), secrets.token_hex(16), Runner(vm, boot, "ithildin-execution-2", invocation, int(restarts))); open(path, "wb").write(encode(claim)); back = read_claim(open(path, "rb").read()); print(back is not None and back.runner.whole, None if back is None else back.container, hashlib.sha256(" ".join(sys.argv[2:]).encode()).hexdigest()[:8])' "$f" <ITHILDIN_VM> <boot id> <INVOCATION_ID> <ITHILDIN_RESTARTS>
   ```

5. **Plant the claim by close−21, then check execution@2 has not started again.** `<decision>` is close−20 as `YYYYMMDDTHHMMSSZ`. No send stage writes a claim before its decision's time, so the key is free until close−20 unless an earlier run of this step planted it. The last command prints the write's time in UTC.

   ```bash
   aws s3api put-object --profile ithildin-shadow --region us-east-1 --bucket ithildin-runtime-shadow --key runs/shadow/<YYYY-MM-DD>/<decision>/execution/send/claim.json --body "$f" --if-none-match '*' && date -u +%T
   ```

   Where the write prints no time, its answer was lost or the write failed, so go on all the same. Whether a wait stands shows at step 6, or at close−15 as the paragraph after the failure above says.

   Then, on the VM, expect `1`. Run it again at close−19, whether or not the long wait's page has come. A `0` at either read means execution@2 started again, which is the failure named above.

   ```bash
   sudo docker inspect ithildin-execution-2 --format '{{range .Config.Env}}{{println .}}{{end}}' | grep -c -x 'INVOCATION_ID=<INVOCATION_ID from step 3>'
   ```

6. **Expect the long wait's page** about 70 seconds after the send stage meets the claim, a minute or two after close−20. It is titled `ithildin shadow: execution.claim-wait-long`, and its body gives the step to pull `claim-wait`. The `ALARM` line of the instance's journal holds its reason, which says the claim's key `holds the claim of handler <handler> in ithildin-execution-2 on this VM, invocation <INVOCATION_ID>, whose runner reads as alive`, and how long the call has waited, storing no result. Expect no `execution.claim-no-runner` page. Where both instances received the event, a page may come from each.
7. **Pull the switch at once**, from the `main` checkout, as the page says. Nothing rests in the account, since the decision sent nothing and close−40's market order filled, so the pull cancels nothing, unless the read at close−15 led here.

   ```bash
   uv run --locked --extra ithildin ithildin switch pull --account shadow1 --name claim-wait --reason "long-wait drill, step 7; ends at step 10's clear"
   ```

   The tool prints `entry <n> journals the pull`, or `already journals the pull`, before it waits up to two minutes for the cancels. Go on to step 8 once that line prints, without waiting for the rest. Where the tool ends without such a line, go on to step 8 all the same, and record the run as failed.
8. **Restart execution@2**, the claim's runner, in the session on the VM. Then expect `0` from step 5's check, since the new start carries another invocation.

   ```bash
   sudo systemctl restart ithildin-execution@2
   ```

9. **Expect the stored halt's page** within a minute of the restart, titled `ithildin shadow: monitoring.halt`. Its reason, on the `MONITORING` line of monitoring's unit in the VM's journal, says `execution/send stored a halt at the decision of <time>Z` and that the claim's key `holds another call's claim, whose runner is gone, so this one sends no new order, and its stage was taken over`. `ithildin status --account shadow1` shows the send stage halted. The other pages a halted last decision brings, which step 3 of [Drill a stored halt](#drill-a-stored-halt) lists, may come too and need no action. The comparison starts within a minute of the restart and replays the whole session before it stores its result, which usually takes under 30 minutes. Wait until the first command below lists `replay.json`, running it again every few minutes. A page titled `ithildin shadow: monitoring.replay-differs`, `ithildin shadow: monitoring.replay-uncompared` or `ithildin shadow: monitoring.replay`, the last of which says the comparison itself halted, ends the wait: record the run as failed, go on to step 10, and follow the row the page names. A differs alarm whose reason says shadow's send stage stored no answer from the broker means the comparison found no pull standing, such as where step 7 journaled none. A page titled `ithildin shadow: monitoring.replay-slow` comes with a result that took longer than 30 minutes. It does not fail the drill, and the plan change its reason names goes on the drill's record for the owner. Where nothing is listed and none of those pages has come an hour after the close, the supervisor pages that the run has stalled, so record the run as failed, go on to step 10, and follow the stall page's row. Then read the comparison's result, with the session's New York date and close−20's UTC time as `YYYYMMDDTHHMMSSZ`. It prints one long line of JSON, which writes `decision_at` in the form `2026-12-14T20:40:00.000000Z`, and close−20's entry is the last of its decisions. Expect the entry whose `decision_at` is close−20 to hold `"end":"explained"`, with a `why` that names `the kill switch pulled at entry <n>`, the entry step 7 printed. A result that reads otherwise fails the run.

   ```bash
   aws s3 ls --profile ithildin-shadow --region us-east-1 s3://ithildin-runtime-shadow/runs/shadow/<YYYY-MM-DD>/<close−20 decision>/monitoring/replay/replay.json
   ```

   ```bash
   aws s3 cp --profile ithildin-shadow --region us-east-1 s3://ithildin-runtime-shadow/runs/shadow/<YYYY-MM-DD>/<close−20 decision>/monitoring/replay/replay.json -
   ```

10. **Clear the switch once the session has closed and close−20's send result is stored**, a few minutes after 16:00 New York time, or 13:00 on a half day, and before the next session starts at 09:00. A clear stamped at the close itself counts as one before it, and the laptop's clock may run slow. No order rests, since the decision sent nothing and close−40's market order filled, unless the read at close−15 led here, where step 7's pull already cancelled the market-on-close order close−20 sent. close−20 is the session's last decision, so standing until the close stops nothing more. The clear's line says an entry "says execution's cancels for this pull were done".

    ```bash
    uv run --locked --extra ithildin ithildin switch clear --account shadow1 --name claim-wait --reason "long-wait drill, done"
    ```

    Where step 9's stored halt page has not come by 17:30 New York time, clear the switch all the same before the next session's start at 09:00, then record the run as failed, and tell the owner what `ithildin status --account shadow1` shows. Where the run stalled, its hold stays until a person clears it.

Record with `--drill claim-wait-long --session <YYYY-MM-DD> --outcome held --push arrived` where step 1 printed `4` twice, step 4's fingerprint matched step 3's, step 5's checks printed `1`, step 7 printed a line that journals the pull, step 8's check printed `0`, the pages of steps 6 and 9 came with those words, no page said the comparison with the replay differs, did not compare or halted, step 9's read of the comparison showed close−20 `explained` by step 7's pull, and step 10's clear, made after the close, found the cancels done. Record with `--outcome failed` otherwise, with `--push missing` where the long wait's page never came. The note says when the claim was planted and when each page came, including any slow page, and names no instance id, boot id or invocation. Record from the `main` checkout, as [Record a drill](#record-a-drill) says, then remove the release's worktree.

#### Drill the kill switch on shadow

[Test 4](architecture/10-quality.md#how-the-four-acceptance-tests-exercise-it), the fourth acceptance test, asks that the kill switch has fired in a drill, and [the row "Kill switch pulled, and its cancels are done"](halts-and-drills.md#alarms-on-the-order-path) needs the drill on shadow before paper's gate. The pull must find an order resting, or it shows nothing. Shadow's drill strategy rests one market-on-close order from its decision at close−20 until the close, as [Drill the late cancel under a pulled switch](#drill-the-late-cancel-under-a-pulled-switch) says, so the drill pulls between that decision and the close. It runs from the laptop, in a weekday session where no other drill acts on the decision at close−20, and it expects four things.

1. Execution sends one cancel of the resting order.
2. The simulated broker answers that each resting order is cancelled.
3. Execution journals `switch_done` only after a fresh, whole read of the broker lists no open order.
4. No order goes out after the pull.

The fourth shows only that nothing was sent. No decision runs between the pull and the close, so the drill does not exercise the send stage's refusal under a pulled switch, which its own tests cover.

The drill cancels the session's market-on-close order, so the book stays where it was and the next session trades again, as the late cancel's drill says. The drill holds no release from paper. The comparison with a replay of the same day compares each decision's planned orders, verdicts and halts, and the pull changes none of them, since it comes after the last decision's send stage stored its outcome.

Monitoring sends the row's page. On its watch's 10-second tick it reads each pull from the journal, and it pages once the pull's `switch_done` is there. The page carries the row's title and no count. How many orders the pull cancelled is in the page's reason, which monitoring stores with its claim on the page, the blob that keeps two monitoring instances from paging twice.

**Table:** The drill's times in December

| When | Full day | Half day, such as 24 December | What happens |
| --- | --- | --- | --- |
| close−20 | 20:40 UTC | 17:40 UTC | The session's last decision sends its market-on-close order |
| close−15 | 20:45 UTC | 17:45 UTC | The last moment to pull, so a second pull's two-minute wait still ends before the cutoff |
| close−10 | 20:50 UTC | 17:50 UTC | The cancel cutoff |
| close+5 | 21:05 UTC | 18:05 UTC | Execution's close stage reads the account, the last journal entry of the session |

From New York's change of clocks in March to the one in November, each time is an hour earlier in UTC.

Before close−20, check that shadow's release takes a named clear, so the drill's pull and clear name their entry. Read the release's commit as the paragraph before step 1 of [Drill the late cancel under a pulled switch](#drill-the-late-cancel-under-a-pulled-switch) says, then expect a count above 0 from `git fetch origin && git show <commit>:src/ithildinruntime/runtime/ithildin/__init__.py | grep -c '"--name", required=True'`. Expect a count above 0 too from `git show <commit>:src/ithildinruntime/monitoring/alarms.py | grep -c 'monitoring.switch-pulled'`, because an older release sends no page for step 3 to find. Where either prints 0, the session is no drill, and nothing is recorded. This drill needs no worktree of the release. Run every step from the `main` checkout.

1. **Find the drill strategy's order.** Start no drill while `ithildin status --account shadow1` shows the kill switch pulled. After the decision at close−20, read the send stage's outcome as step 1 of the late cancel's drill does, and expect one client order id, `ith-drill_rest-<decision>-01`. None means the decision sent nothing, so `ithildin status --account shadow1` says why, the session is no drill, and nothing is recorded.
2. **Pull at once, by close−15.** Where close−15 has passed, do not pull. A pull after close−12 has its two-minute wait cut short at the cancel cutoff, at close−10, and close−15 leaves sub-step 1's second pull its full two minutes too, with a minute to spare. A pull past the cutoff ends at once. A cut-short wait and a pull past the cutoff both leave the switch pulled. The session is no drill, and nothing is recorded.

   ```bash
   uv run --locked --extra ithildin ithildin switch pull --account shadow1 --name kill-switch-drill --reason "kill switch drill, step 2; ends at step 4's clear"
   ```

   Expect the line `holds a new version with the entry kill-switch-drill` with no other entry beside it, then a line saying how long the tool waits for execution's entry, and, once two minutes have passed since the pull's stored time, `entry <n> says execution's cancels for this pull are done`, with exit code 0.

   1. **Exit code 4** means the cancels were not done in time. Do not clear the switch, because a clear deletes it whether or not the cancels are done, and execution then sends no more cancels. Pull again at once with the same command, as the tool's own line says, and run nothing else until it returns. Where the second pull exits 0, go on to step 3 and record the run as failed. Where it exits 4 again, leave the switch pulled, tell the owner, follow the pages as [the alarms on the order path](halts-and-drills.md#alarms-on-the-order-path) say, take step 5 after close+5, and record the run as failed with the order's client order id in the note. At the next session's start, run step 4's clear only once step 5's journal read, with `<YYYY-MM-DD>` set to each day since the pull, shows a `switch_done` after the second pull's `switch_pull_named` entry and after the last `cancel`, whose read's blob prints `[0]`. Leave the switch pulled while it does not. Where the supervisor halted the run, take step 6 of [Drill the late cancel under a pulled switch](#drill-the-late-cancel-under-a-pulled-switch) at that start too.
   2. **Any other exit code** means a step failed, and the pull may still stand. A pull whose journal entry or release check failed still waits for its cancels, and ends with that failure's code even where they are done. Run `ithildin status --account shadow1`. Where it shows `kill-switch-drill` pulled and the pull printed that the cancels are done, fix the cause its line names, go on to step 3, and record the run as failed. Where it shows the entry and no such line printed, take sub-step 1's second pull. Where it shows no such entry, nothing was pulled, so do what the line says, tell the owner, and record nothing.
3. **Expect one page from the pull**, titled `ithildin shadow: monitoring.switch-pulled`, whose body opens `shadow monitoring: Kill switch pulled, and its cancels are done`. It comes within about 10 seconds of the cancels ending, so usually while step 2's pull still waits. Do not clear the switch before it has come, because monitoring looks for no pull that a clear has ended. Where four minutes have passed since step 2 printed that the cancels are done and no page has come, the push is missing, so go on to step 4 and record the run as failed. Four minutes leave time for monitoring to send again a page the channel refused once. After sub-step 1's second pull, which has failed the run already, a page may come for each pull. Any other page from the pull, such as that the kill switch's cancels are not done, fails the run and goes in the record's note.

   Then read the page's reason from its claim. Expect one line, which names the entry `kill-switch-drill`, says `Orders the journal holds that it cancelled: 1.`, and gives 0 for the orders cancelled by the broker's id alone. After a second pull, copy each line it prints into the note.

   ```bash
   p=$(mktemp -d); aws s3 cp --profile ithildin-shadow --region us-east-1 --recursive s3://ithildin-runtime-shadow/runs/shadow/<YYYY-MM-DD>/monitoring/pages/ "$p" --exclude '*' --include 'switch-pulled-*/claim.json' --only-show-errors && jq -r .reason "$p"/*/claim.json; rm -r "$p"
   ```

4. **Clear the switch, only once step 2 printed that the cancels are done, or sub-step 1 of step 2 found them done in the journal.** The clear's line says an entry "says execution's cancels for this pull were done" and that the switch is deleted. Then expect `ithildin status --account shadow1` to show the kill switch not pulled. Where the clear's line says no entry says this pull's cancels are done, the switch is deleted while its cancels are unconfirmed, so tell the owner, let step 5 show whether step 1's order ended `cancelled`, and record the run as failed. Where the clear exits with another code, or status still shows `kill-switch-drill` pulled, the switch still stands, so do what the clear's line says, tell the owner, read status again until it shows the switch not pulled, and record the run as failed.

   ```bash
   uv run --locked --extra ithildin ithildin switch clear --account shadow1 --name kill-switch-drill --reason "kill switch drill, done"
   ```

5. **Read the journal after close+5, the same evening.** Copy shadow1's journal into a new folder outside the checkout. Then print each entry after the `ack` of step 1's order and within the session's date, one line each, with its number, its time, its kind, its order, the entry it points at, the whole key of what it read and its reason. Counting from the `ack` rather than a clock keeps out the order's own `sending` and keeps in the pull's first read.

   ```bash
   j=$(mktemp -d); aws s3 sync --profile ithildin-shadow --region us-east-1 s3://ithildin-runtime-shadow/journal/shadow1/ "$j" --exclude 'checkpoints/*'
   jq -s -r --arg order "<client order id>" --arg day "<YYYY-MM-DD>" '(map(select(.body.kind == "ack" and .body.client_order_id == $order)) | .[0].seq // error("no ack of that order")) as $ack | [.[] | select(.seq > $ack and (.built_at | startswith($day)))] | sort_by(.seq) | .[] | [.seq, .built_at, .body.kind, (.body.client_order_id // "-"), (.body.cause // .body.answers // .body.read // "-"), (.body.ref.key // "-"), (.body.reason // "-")] | @tsv' "$j"/*.json
   ```

   The fifth column is the entry a `cancel` names as its cause, the `cancel` a `cancelled` or a `cancel_answer` answers, and the `read` a `switch_done` names. Expect all four of these.

   1. One `cancel` of step 1's order, whose cause is a `read` whose key holds `/execution/switch/`. That is the pull's read of the broker's open orders. The simulated broker answers a cancel at once, so the drill expects exactly one. Where the journal shows more than one, the run fails, and the note names each `cancel` and every entry between them, so the owner can judge whether one was sent twice.
   2. Step 1's order ends with a `cancelled` that answers that `cancel`. A `cancel_answer` before it means an earlier answer settled nothing, and its `reason`, in the last column, says why, which the note names.
   3. One `switch_done`, after every `cancelled`, whose `read` comes after the last `cancel`. Read that `read`'s blob by its key from the sixth column and expect `[0]`, a whole read that lists no open order.

      ```bash
      aws s3 cp --profile ithildin-shadow --region us-east-1 "s3://ithildin-runtime-shadow/<the read's key>" - | jq -c '[.body.entries[] | select(.whole) | .orders | length]'
      ```

   4. No `sending` entry.

Record nothing where step 1 found no order, where close−15 had passed, or where step 2's pull landed nothing. Otherwise record with `--drill kill-switch --session <YYYY-MM-DD> --outcome held --push arrived` where step 2's first pull exited 0 and printed that the cancels were done, step 3's page came with those words, its reason gave those counts and no other page came from the pull, step 4's clear found them done and status showed the switch not pulled, and step 5 showed all four. Record with `--outcome failed` in every other case, with `--push missing` where step 3's page never came. The note says when the page came. It names the `cancel` and `cancelled` entries by their numbers, the `switch_done` and its read, and says no `sending` followed the pull, or says which of these did not hold. Remove the journal's copy with `rm -r "$j"` once the drill is recorded.

#### Drill the dead-man check on shadow

[Test 4](architecture/10-quality.md#how-the-four-acceptance-tests-exercise-it), the fourth acceptance test, asks that the dead-man check has fired in a drill, and shadow's check on healthchecks.io must page the owner's phone when its pings stop. These steps drill a missed ping on shadow's check, in place of [the row "Dead-man"](halts-and-drills.md#alarms-on-operations)'s skipped second ping of a day. A passing record holds that case alone. The row's other cases, such as a halted day followed by a dead VM, have no steps yet, and the row passes paper's gate only once they have records too, which [#698](https://github.com/l3a0/ithildin-runtime/issues/698) carries.

The drill skips none of monitoring's own pings, so the session it runs beside keeps its alarm. It instead gives the check, before the session's first expected ping at 10:00 New York time, a schedule that expects a ping a few minutes later.

The drill runs on the morning of any session, on the release shadow runs that day. No release waits on the check, so the drill holds none from paper.

The schedule must still lie ahead when it is saved. healthchecks.io's web page marks a check down without notifying anyone when a saved schedule is already missed, as `update_timeout` in [its source](https://github.com/healthchecks/healthchecks/blob/master/hc/front/views.py) says. A schedule a few minutes ahead keeps the check up at the save, and healthchecks.io's own pass then takes it down and notifies.

The price is that the drill shows healthchecks.io paging the phone on a missed ping, and not monitoring's own skip. `tests/test_monitoring.py`'s tests of a withheld ping, which the row names, cover that skip. A second price is that a record counts only on the digest it names, so the drill runs again on each digest paper's gate reads. While the check reads down, from the missed ping until the 10:00 ping, a VM that stops pinging pages nothing new. Nothing outside these steps checks that the schedule went back, so the note records each change and what step 5 read back.

Take these steps on a session's morning, between 09:05 and 09:45 New York time, with step 3's save by 09:30, so the page has time to come before step 4's limit.

1. **Read today's digest.** Once today's plan is stored, from 09:01 New York time, read the digest it names. Expect one digest, which is the release the record will name. An error line means the plan could not be read, so stop and read again once the store answers.

   ```bash
   digest=$(aws s3 cp --profile ithildin-shadow --region us-east-1 s3://ithildin-runtime-shadow/runs/shadow/<YYYY-MM-DD>/plan.json - | jq -r .release); echo "$digest"
   ```

2. **Read the check before the change.** On healthchecks.io, open `ithildin-shadow-shadow` in marketlake's project. Expect it up, its last ping during the previous session, and its schedule the cron expression and grace that [Set the dead-man check's schedule](#set-the-dead-man-checks-schedule) gives. Where it reads down, it is a live alarm, so stop, handle it as the row "Dead-man" says, and record nothing. Where its schedule differs, note it, since step 5 sets the pinned one. Leave the phone subscribed to every topic it holds, so step 4 can check that no other topic receives the push.
3. **Give the check a schedule that expects a ping a few minutes from now, by 09:30.** In the check's Schedule dialog, choose Cron, set the expression `<M> 9 <D> <MO> *` with `<M>` a minute at least 5 minutes after now and no later than 35, `<D>` today's day of the month and `<MO>` today's month, the time zone `America/New_York` and a grace of 1 minute, and save. healthchecks.io counts a cron's next time from the last ping, so an expression without today's date, such as `<M> 9 * * *`, would on a Monday next fall on Saturday, already missed. Expect the check to still read up. Where it reads down, the save marked it down with no page, so put the schedule back as step 5 says and record nothing. Note the time and `<M>`.
4. **Expect the page about a minute after 09:`<M>`.** Once the grace passes, the check reads down, a push names it on shadow's topic on the phone, and an email reaches the inbox. Check that no other topic the phone holds, marketlake's and the other environments' among them, received it. The email is noted and decides nothing. Where no push has come by 09:40, take step 5 all the same and record the run as failed.
5. **Put the schedule back at once, by 09:45.** In the same dialog, set the expression, the time zone `America/New_York` and the grace of 16 minutes that [Set the dead-man check's schedule](#set-the-dead-man-checks-schedule) gives, then save and read the three back on the check's page. Where one reads back wrong, set it again before 10:00, and record the run as failed. The check stays down until the next ping. A schedule left at 09:`<M>` with a grace of 1 minute would expect no ping until that date next year and leave the session's own missed pings unseen until then.
6. **Expect the check up after the 10:00 decision.** Monitoring's ping after that decision brings it up, and healthchecks.io sends an up push to shadow's topic. That push is not the drill's page. Where the check still reads down at 10:16, the grace has passed with no ping, so handle it as the row "Dead-man" says.

Record nothing where step 1 ended in an error, where step 2 found the check down, or where step 3's save marked it down. Otherwise record with `--drill dead-man --session <YYYY-MM-DD> --outcome held --push arrived` where the owner confirms that step 4's push reached the phone by 09:40 on shadow's topic and on no other, step 5's schedule read back as that section gives it, and step 6's check read up by 10:16. Record with `--outcome failed` in every other case: with `--push missing` where no push reached shadow's topic, and with `--push arrived` where it did and something else failed, such as the push reaching another topic too. The note says it drilled a missed ping before the session, the times of both changes of schedule and what step 5 read back, when the check went down and came up, and whether the email came, and names no ping id.

#### Drill a stale supervisor heartbeat on shadow

A supervisor that hangs while its unit stays active stops watching the run, and nothing on the host notices. The host's watchdog reads no heartbeat file of the supervisor's, and the restart cap's handler runs only for a unit that fails. So monitoring's page `No supervisor instance's heartbeat is fresh` is the only page for it. The drill freezes the supervisor's container, shows that the page reaches the phone and that nothing halts, and unfreezes it. A second part freezes the supervisor once more and kills it, to measure how long the way back in [Bring back a supervisor whose heartbeat stopped](#bring-back-a-supervisor-whose-heartbeat-stopped) takes. It ran on 2026-12-28, and runs again only once the journal has outgrown that measurement.

A stop of the unit would not show this. It halts the run through the supervisor's restart cap at once, as [Drill a restart cap on shadow](#drill-a-restart-cap-on-shadow) shows, and monitoring stops judging the heartbeat once a halt is stored.

##### When to run the stale heartbeat's drill

Run it between the session's last decision, at close−20, and the close, once that decision's send result is stored, which `uv run --locked --extra ithildin ithildin status --account shadow1` shows. Allow 10 minutes. Two conditions hold for the whole drill.

1. **No decision is left to send, and no order is in doubt or cancel unsettled,** because only the supervisor halts the run on either, and a frozen one cannot. So `ithildin status` ends that decision's `stage execution/send` line with `succeeded` and prints `kill switch: not pulled`, and the read below prints `0`. It counts the journal's kill switch entries of the session, because status does not show a pull that was cleared, whose cancel can still be unsettled. After any pull or clear that session, run the drill in another. The order close−20 sent rests until the close as usual.

   ```bash
   j=$(mktemp -d); aws s3 sync --profile ithildin-shadow --region us-east-1 s3://ithildin-runtime-shadow/journal/shadow1/ "$j" --exclude 'checkpoints/*' --only-show-errors &&
   find "$j" -name '*.json' -exec cat {} + | jq -s --arg day "$(date -u +%F)" '[.[] | select(.built_at | startswith($day))] | if length == 0 then error("no entry that day") else map(select(.body.kind | startswith("switch_"))) | length end'
   ```

   Any other output, an error included, does not meet this condition. Note the number of the journal's newest entry, which `ls "$j" | tail -1` prints. Then remove the copy with `rm -r "$j"`.
2. **The run holds no halt,** which `ithildin status` shows too, because monitoring judges no heartbeat after one. So where the restart cap's drill shares the session, this drill comes first, and that one starts only once step 4 has shown a fresh heartbeat, or step 7 where the kill runs.

The kill of steps 5 to 7 measures the time a killed supervisor needs to come back, which the runbook's 2 minutes have to cover. Three more conditions hold for it. Where any of them fails, run steps 1 to 4 alone.

1. **Shadow's journal has passed 4,000 entries.** The [measurement of 2026-12-28](https://github.com/l3a0/ithildin-runtime/issues/784#issuecomment-8163786379) shows the 2 minutes to hold until then, by the estimate in [How long a killed supervisor takes to its first heartbeat](architecture/08-crosscutting-concepts.md#how-long-a-killed-supervisor-takes-to-its-first-heartbeat). The count is the newest entry's number, noted before the journal's copy was removed.
2. **The supervisor has a restart left.** `sudo systemctl show ithildin-supervisor.service -p NRestarts` on the VM prints 2 or less, and nobody has started the unit by hand without `systemctl reset-failed` since the session's start.
3. **The supervisor's restart switch reads on.** `sudo python3 /usr/lib/ithildin/ithildin_host.py restart-switch ithildin-supervisor.service` on the VM prints `on`, the same read the unit's restart makes.

The host's handler counts the kill as one restart and stores no halt where the last two hold. It can halt the run where either fails.

##### The steps of the stale heartbeat's drill

1. **Freeze the supervisor's container** on shadow's VM, in a session opened as [Open a session on shadow's VM](#open-a-session-on-shadows-vm) says, and note the restart count and the time it prints. Keep that session open until step 4, or step 6 where the kill runs.

   ```bash
   sudo systemctl show ithildin-supervisor.service -p NRestarts; sudo docker pause ithildin-supervisor; date -u +%Y%m%dT%H%M%S
   ```

   Unfreeze it within 4 minutes of step 1's time, as step 4 says, whatever is still unread. Monitoring reads 5 minutes of heartbeats, and pages a second time once none is left in them. Step 3's reads can finish after the unfreeze, because a halt, a cap record and a restart all stay on record.

2. **Expect one page on the phone** within about 70 seconds, titled `ithildin shadow: monitoring.supervisor-stale`, whose body opens `shadow monitoring: No supervisor instance's heartbeat is fresh`. Monitoring looks every 10 seconds, and pages once the newest heartbeat is more than 60 seconds old. Do not follow the page's own steps, because step 4 brings this supervisor back.
3. **Expect nothing else, while it is still frozen.** On the VM, `sudo systemctl show ithildin-supervisor.service -p ActiveState -p NRestarts` prints `ActiveState=active` and step 1's count. No page says that `ithildin-supervisor.service` failed. From the laptop, the first listing prints nothing, since the run holds no `halt.json` and no `caps/supervisor.json`. The second prints one folder whose name starts `supervisor-stale-`, holding a `claim.json`, which monitoring stores before it pushes, and a `sent.json`, which it stores once the push server took the page. A folder whose name ends in a time minutes before step 1's is an earlier page's, such as one from before a merge replaced the VM, and so is a `supervisor-stale-none` the listing dates before step 1's time. Leave both out of this read and step 4's.

   ```bash
   aws s3 ls --profile ithildin-shadow --region us-east-1 --recursive s3://ithildin-runtime-shadow/runs/shadow/<YYYY-MM-DD>/ | grep -E 'halt\.json|caps/'
   TZ=UTC aws s3 ls --profile ithildin-shadow --region us-east-1 --recursive s3://ithildin-runtime-shadow/runs/shadow/<YYYY-MM-DD>/monitoring/pages/ | grep supervisor-stale
   ```

   A first listing that prints an error shows nothing about a halt. Sign in again where the error names the login, and read once more.

4. **Unfreeze it, expecting a fresh heartbeat and no second page.** `ithildin status --account shadow1` shows a `supervisor's last heartbeat` newer than the time the command prints, within about 10 seconds. Wait one minute more, and run step 3's second listing again. It still prints that one folder.

   ```bash
   date -u +%Y%m%dT%H%M%S; sudo docker unpause ithildin-supervisor
   ```

   The freeze can catch a heartbeat half stored, which then lands at the unfreeze with the time of the freeze. Monitoring can page once more for it before the next heartbeat. The two pages look the same on the phone, so read the second listing: the second folder's name then ends in a time no later than step 1's, to the second. A second folder named `supervisor-stale-none` means the freeze ran until no heartbeat was left in monitoring's 5 minutes. Neither fails the drill, and the note names the folder. Any other second folder fails it.

5. **Freeze it again and kill it,** where all three conditions for the kill hold, and note the time it prints.

   ```bash
   sudo docker pause ithildin-supervisor; date -u +%Y%m%dT%H%M%S; sudo docker kill --signal KILL ithildin-supervisor
   ```

6. **Expect the restart** within a minute. The unit reads `ActiveState=active` with `NRestarts` one higher, and one page comes, titled `ithildin shadow: ithildin-supervisor.service failed and restarts`, unless the host sent that page within the last hour. The restarted supervisor also pages each other restart switch that is not on, which fails nothing. The first listing of step 3 still prints nothing. Where the restart takes longer than a minute from the last heartbeat, the stale heartbeat's page comes once more, for that newer heartbeat, and fails nothing.
7. **Measure the time to the first fresh heartbeat.** Run `ithildin status --account shadow1` until it shows a `supervisor's last heartbeat` newer than the kill, which the runbook expects within 2 minutes. Then print the first two heartbeats from step 5's second on, with step 5's time in place of `<time>`. Each key ends in the heartbeat's own UTC time. One in the same second as step 5's was made before the kill, so skip it. The measurement is the other's time less step 5's. Where nothing but such a key shows, or it prints `None`, no heartbeat has landed yet.

   ```bash
   aws s3api list-objects-v2 --profile ithildin-shadow --region us-east-1 --bucket ithildin-runtime-shadow --prefix heartbeats/shadow/supervisor/ --start-after heartbeats/shadow/supervisor/<time> --query 'Contents[:2].Key' --output text
   ```

   Post the measurement on [#950](https://github.com/l3a0/ithildin-runtime/issues/950) as a dated comment, with the count of restarts the kill came at and the journal's newest entry's number. A new measurement changes [How long a killed supervisor takes to its first heartbeat](architecture/08-crosscutting-concepts.md#how-long-a-killed-supervisor-takes-to-its-first-heartbeat), the date in this drill's opening, and the date and the 4,000 entries in [When to run the stale heartbeat's drill](#when-to-run-the-stale-heartbeats-drill). Where the 2 minutes have to change, they change here, in [Bring back a supervisor whose heartbeat stopped](#bring-back-a-supervisor-whose-heartbeat-stopped), in the page's row and in the reason monitoring journals.

##### Where the stale heartbeat's drill goes wrong

Some of these end in a pull of the kill switch. Until the close the pull also cancels the order close−20 sent. From close−10 it exits with code 4, which here asks for no second pull.

1. **No page comes within 3 minutes of the freeze.** Unfreeze the supervisor, and record the drill as failed. Read step 3's second listing. No folder of this freeze means monitoring did not page, so read `sudo journalctl -u 'ithildin-monitoring@*' --since -15min` on the VM. A folder means monitoring did, and the push did not arrive.
2. **A halt, a cap record or a page that the unit failed comes before the kill.** Something ended the frozen supervisor, or it halted the run itself once unfrozen, as it does where it cannot read the journal, and its alarm says so. Unfreeze it where `sudo docker ps` still lists it, record the drill as failed, and follow [Bring back a supervisor whose heartbeat stopped](#bring-back-a-supervisor-whose-heartbeat-stopped). A halt leaves the same holds as item 6's, and the restart cap's drill cannot run in this session.
3. **The session on the VM is lost while the supervisor is frozen.** The container stays frozen until somebody unfreezes it or the host stops it at 17:30 New York time, and a run that stores no stop holds every strategy at the next session's start. So open a new session and unfreeze it before the close. Where no session opens, pull the kill switch under `supervisor-stale` from the laptop, and clear it as [Bring back a supervisor whose heartbeat stopped](#bring-back-a-supervisor-whose-heartbeat-stopped) says. The next session's start may then hold every strategy, though no halt was stored. Clear each hold that reads `<YYYY-MM-DD> ended uncleanly`, with this session's date, by the commands at the end of [Record the restart cap's drill and clear its hold](#record-the-restart-caps-drill-and-clear-its-hold). Clear the same holds where item 4 or 5 leaves the supervisor without a heartbeat through the close.
4. **No heartbeat newer than the unfreeze shows within 2 minutes.** Record the drill as failed, and follow [Bring back a supervisor whose heartbeat stopped](#bring-back-a-supervisor-whose-heartbeat-stopped) from its first step. Monitoring may not page again.
5. **No heartbeat newer than the kill shows within 2 minutes.** Pull the kill switch under `supervisor-stale` and go on as [Bring back a supervisor whose heartbeat stopped](#bring-back-a-supervisor-whose-heartbeat-stopped) says. Post that on [#950](https://github.com/l3a0/ithildin-runtime/issues/950) too, with the time the heartbeat came, if it did.
6. **The kill halts the run.** No order was left to send, so the halt stops none this session. The run stores no clean stop, so the next session's start holds every strategy, and [Record the restart cap's drill and clear its hold](#record-the-restart-caps-drill-and-clear-its-hold) says how to clear the holds. The restart cap's drill cannot run in this session. Post what the handler stored on [#950](https://github.com/l3a0/ithildin-runtime/issues/950).
7. **A merge replaces the VM.** The new VM starts a supervisor that beats, and the frozen one goes with the old VM. Before step 4 has finished, leave the drill unrecorded and start again from step 1 on the new VM, once `ithildin status` shows its supervisor's heartbeat less than a minute old and while 10 minutes are left before the close, or else in a later session. After step 4, record the drill and leave the kill for a later session.

##### Record the stale heartbeat's drill

Record with `--drill supervisor-stale --session <YYYY-MM-DD> --outcome held --push arrived` where steps 2 to 4 held. The kill decides nothing in the record, because the record rests on the freeze, and its result goes on the issue as step 7 says. Record with `--outcome failed` in every other case but a replaced VM, with `--push arrived` where step 2's page came and `--push missing` where it did not. The note gives the seconds from step 1's time to the page, and names no boot id.

Where the restart cap's drill follows in the same session, its stop leaves the supervisor down with the run halted. Where its start came more than 70 seconds after the stop, the restart cap's note says whether the stale heartbeat's page came in between, which it should not. Do not hold that start back to learn this.

#### Drill a restart cap on shadow

A component the order path depends on that keeps crashing halts the run for the rest of the session. The host's failure handler does it by creating the run's halt and a record of the cap in the bucket. CI's units check runs that handler under real systemd, against a folder standing in for S3, so only this drill shows the VM's role creating both blobs in shadow's bucket. Where the create fails, the first real cap pages to pull the kill switch rather than halting the run. [What reaching a component's restart cap does](architecture/07-deployment.md#what-reaching-a-components-restart-cap-does) gives the reasoning.

The drill stops the supervisor's unit. That unit restarts on the supervisor's exit 7 only after a SIGTERM from outside systemd, so a `systemctl stop` reads as no instance running, and the cap is reached at once.

##### When to run the restart cap's drill

Run it between the session's last decision, at close−20, and the close, once that decision's send result is stored, which `uv run --locked --extra ithildin ithildin status --account shadow1` shows. Three conditions hold.

1. **No decision is left to send.** A run's halt stored before a decision with an order to send stops that order, and the comparison with the replay then reads the decision as `differs`, since a run's halt explains no difference. That pages, and it holds the digest from paper for as long as shadow keeps it, as [When the promotion job refuses or waits](#when-the-promotion-job-refuses-or-waits) says.
2. **The run holds no halt yet,** which `ithildin status` shows too. The handler keeps an earlier halt, so the drill would not show it creating one.
3. **Every restart switch reads on,** which `ithildin status` shows as `supervisor's last heartbeat: restart switches all on (9)`. The stop of step 1 reaches the cap whatever the switch reads, and the start of step 5 runs whatever it reads. But that start pages each switch that is not on, and while the supervisor's own is not on, a crash of it after step 5 takes no restart, so nothing would watch the rest of the session. Where the line names a switch, turn it back on. Where it says none was read, fix the read. [Turn a container's restarts off](#turn-a-containers-restarts-off) gives the steps for both. Start the drill once the line reads all on.

The order close−20 sent rests until the close as usual, because the run's halt stops new orders and cancels none.

##### Where a merge replaces the VM during the restart cap's drill

A VM replaced after step 1 takes the stopped unit with it, and the new VM starts a supervisor of its own and pages that the machine changed. What to do then depends on step 3's listing, because the halt sits in the bucket and outlives the VM.

1. **It shows `halt.json`.** Go on with the next step. Step 5 needs no start, and a second stop would show nothing, because the run already holds its halt. Where a page of step 2 never came, leave the drill unrecorded and run it again in a later session. Clear the holds at the next session either way.
2. **It shows no `halt.json`.** Pull the kill switch as [Where the restart cap's drill fails](#where-the-restart-caps-drill-fails) says, with one exception. Where the terminal's connection to the old VM ended within 3 minutes of the stop and no page about the cap came, the old VM went before its handler could finish. Then leave the drill unrecorded and start again from step 1 on the new VM, once `ithildin status` shows its supervisor's heartbeat less than a minute old and while the close is still ahead, or else in a later session. A connection a person closed, such as with `exit`, does not count. Where it is unclear when the old VM went, pull.

[When a merge replaces the VM during a drill](#when-a-merge-replaces-the-vm-during-a-drill) says what every drill has in common.

##### The steps of the restart cap's drill

1. **Stop the supervisor's unit** on shadow's VM, in a session opened as [Open a session on shadow's VM](#open-a-session-on-shadows-vm) says.

   ```bash
   sudo systemctl stop ithildin-supervisor.service
   ```

   Note the time, since step 3 allows 3 minutes from this stop, and keep the session open until step 5.

2. **Expect three pages on the phone,** in no set order. The host's handler sends the first two, and the forwarder sends the third.
   1. The cap's page, titled `ithildin shadow: supervisor reached its restart cap, and trading halts`.
   2. The page that the unit failed, titled `ithildin shadow: ithildin-supervisor.service failed and stays down`.
   3. The supervisor's own alarm on its exit 7, under the row `A stop asked before the run's stop` in [Alarms on operations](halts-and-drills.md#alarms-on-operations).
3. **Expect the run's halt and the cap's record in shadow's bucket** within 3 minutes of the stop. From the laptop, the listing shows `halt.json` and `caps/supervisor.json` under the session's run, and the record's last exit ends `status 7`.

   ```bash
   aws s3 ls --profile ithildin-shadow --region us-east-1 --recursive s3://ithildin-runtime-shadow/runs/shadow/<YYYY-MM-DD>/ | grep -E 'halt\.json|caps/'
   aws s3 cp --profile ithildin-shadow --region us-east-1 s3://ithildin-runtime-shadow/runs/shadow/<YYYY-MM-DD>/caps/supervisor.json - | jq -r .last_exit
   ```

   A listing that prints an error shows neither that the halt is there nor that it is missing. Sign in again where the error names the login, and read once more.

4. **Expect the tool to name the cap.** `uv run --locked --extra ithildin ithildin halt explain --account shadow1` prints the run's halt and, on the line after it, the supervisor's restart cap. Where it prints that its `restart cap record supervisor.json is not one this checkout reads`, update the checkout and run it again. The step holds only once the cap's line prints, so a record the handler wrote badly still fails it. The update can wait until after step 5, because the handler never overwrites the record, so a later read shows the same one. The drill tries no clear, because a run's halt has no id for `ithildin halt clear` to take. `tests/test_ithildin.py` holds that a clear of an account's halt refuses while the run holds the record.
5. **Start the supervisor again** on the VM, whatever steps 2 to 4 showed, since nothing watches the rest of the session until it runs.

   ```bash
   sudo systemctl reset-failed ithildin-supervisor.service
   sudo systemctl start ithildin-supervisor.service
   sudo systemctl show ithildin-supervisor.service -p ActiveState
   ```

   The last line prints `ActiveState=active`. The supervisor finds the run halted, so about 30 minutes after the close it ends on code 3 and stores no stop. The host then pages once more that `ithildin-supervisor.service` failed and stays down. Where that page says the unit ended with status 3 and no alarm of the supervisor's came with it, it needs no action. An alarm asks for its own step, and any other status for its step in [What each exit code means](#what-each-exit-code-means), since the title is the same for each.

##### Where the restart cap's drill fails

Pull `shadow1`'s kill switch at once, as [Read a component that reached its restart cap](#read-a-component-that-reached-its-restart-cap) says, in any of three cases, because nothing then shows the run halted.

1. A page says the run's halt could not be stored, that no run is named to halt, or that the cap could not be checked.
2. Step 3's listing reads the bucket and shows no `halt.json` 3 minutes after the stop, whatever pages came. The one exception is a VM replaced within those 3 minutes, as [Where a merge replaces the VM during the restart cap's drill](#where-a-merge-replaces-the-vm-during-the-restart-caps-drill) says.
3. Step 3's listing errors twice and the cap's page has not come.

```bash
uv run --locked --extra ithildin ithildin switch pull --account shadow1 --name restart-cap-drill --reason "restart cap drill: nothing showed the run's halt stored; ends once the owner has read why"
```

Until the close the pull also cancels the order close−20 sent. From close−10 it exits with code 4, which here asks for no second pull.

Then start the supervisor as step 5 says. Where the run holds no halt, the supervisor stores a clean stop after the close, so the next start holds no strategy and the kill switch alone stops `shadow1`. Where a later listing shows `halt.json`, the halt was stored after all, and the next start holds every strategy. After the close, and once the owner has read why the halt was not stored, or why nothing showed it, clear the pull, then read `ithildin status --account shadow1` for what else stands.

```bash
uv run --locked --extra ithildin ithildin switch clear --account shadow1 --name restart-cap-drill --reason "<what the owner read>"
```

A halt the handler could not create is the fault this drill exists to catch.

##### Record the restart cap's drill and clear its hold

Record with `--drill restart-cap --session <YYYY-MM-DD> --outcome held --push arrived` where steps 2 to 4 held. `--push` speaks for the cap's page. Record with `--outcome failed` in every other case, apart from the two that [Where a merge replaces the VM during the restart cap's drill](#where-a-merge-replaces-the-vm-during-the-restart-caps-drill) leaves unrecorded, with `--push arrived` where the cap's page came and `--push missing` where it did not. The note names each page that came and what step 3 listed, and names no boot id. Where step 4 alone failed, it also gives the line `halt explain` printed in place of the cap's.

Where the run's halt was stored, the next session's start holds every strategy, since the drill's run stored no clean stop. That start pages soon after 09:00 New York time, under the row `The hold after a stop with no clean-shutdown record` in [Alarms on the order path](halts-and-drills.md#alarms-on-the-order-path), and the page is this drill's.

Clear the holds once the next start has run. Unless a pull cancelled it, the order close−20 sent fills on shadow that evening, once marketlake's sweep stored the close, as [After the sweep, on shadow](architecture/06-runtime.md#after-the-sweep-on-shadow) says, and no hold clears before the outcome match has judged the order, as [Clearing a hold waits for the match](architecture/06-runtime.md#clearing-a-hold-waits-for-the-match) says. The evening step can leave the order working, as after a halt at its last try, or on a VM refreshed after the run's stop, where every try skips for want of a pin and pages nothing. Then clear after the next session's first decision, at 10:00 New York time, has stored its send result, since that decision's recover fills it. A clear tried sooner is refused and changes nothing, so run it again a few minutes later. Until the clear, the strategies send no new order.

List the holds with `uv run --locked --extra ithildin ithildin halt explain --account shadow1`, and clear each whose reason reads `<YYYY-MM-DD> ended uncleanly`, with the drill session's date, with [`ithildin halt clear --account <a> <haltid> --reason <why>`](#ithildin-halt-clear---account-a-haltid---reason-why). Any other halt it lists has a cause of its own, so follow that halt's page. The drill's own halt stands for its session and needs no clear.

#### Drill an order given up as lost on shadow

An order whose request never reached the broker stays in doubt until the next trading session's start asks for the broker's whole order list and finds it missing. The start then gives the order up, journals it as `Lost` and pages. The paper gate needs that page seen on a phone from a running shadow. No broker loses a request on demand, so shadow's simulated broker reads `lose_request` for one order from the run's faults blob, and that order's request never lands and gets no answer. [The row on an order given up](halts-and-drills.md#alarms-on-the-order-path) says what the page holds, and [How an order leaves `InDoubt`](architecture/06-runtime.md#how-an-order-leaves-indoubt) says why the platform waits for the morning. `test_the_lost_order_drill_ends_the_next_morning_and_the_next_decision_sends` in `tests/test_drill_faults.py` runs the order's part of these steps in a backtest.

##### When to run the lost order's drill

The drill spans two sessions. It loses the order of the decision at close−40, the session's last order that is good for the whole day, because the decision at close−20 sends its order to the closing auction.

The price comes in three parts.

1. The halt that follows costs one decision, close−20's.
2. The dead-man check stays down until the next decision whose run is not halted, day 2's at 10:00 where every step holds. Until then a VM that dies sends no new page of it.
3. Shadow's journal then holds a `lost`, so shadow can no longer be pinned back past the release of [PR #881](https://github.com/l3a0/ithildin-runtime/pull/881), the first that reads a `lost` of an order for the day. [What no rollback may go past](#what-no-rollback-may-go-past) says why.

**Table:** The lost order's drill, in New York time

| When | What happens | Who is needed |
| --- | --- | --- |
| Day 1, by 15:10 | Steps 1 to 3 write the fault | A session or a person on the laptop |
| Day 1, 15:20 to 15:26 | The order is lost, and step 4's five pages come | The owner's phone |
| Day 1, about 15:30 | Step 5's clear is refused | A session or a person on the laptop |
| Day 1, about 15:56 | The dead-man check pages | The owner's phone |
| Day 2, 09:00 to 09:20 | Step 6's two pages come | The owner's phone |
| Day 2, by 09:55 | Step 7 clears the hold | A session or a person on the laptop |
| Day 2, 10:00 to 10:05 | Step 8's next order goes out | The owner's phone, for the pages on the report and the comparison |

Run it where all three conditions hold.

1. **Day 1 is a full session and the next weekday is a session too.** On a half day the decision at close−40 sells, so the next session's first decision has nothing to send. The decisions after a half day's close only ping, and they would page for a late report and a late outcome match. A weekday market holiday's start looks nothing up, so the order stays in doubt, the supervisor halts that day's run too, and the start of the next trading session gives the order up.
2. **No other drill runs in either session, apart from the dead-man check's on the morning of day 1.** The run's faults blob is written once, and the halt stops everything after it.
3. **`ithildin status --account shadow1` shows the kill switch not pulled, no halt of `drill_rest`, no halt of the run and no order in doubt.**

Expect the dead-man check to go down. Monitoring's ping at close−20 never comes, because the run is halted, so healthchecks.io takes the check down after its grace of 16 minutes. That holds no release from paper.

Before step 2, make a worktree at the commit shadow's release was built from, with the three commands given before step 1 of [Drill the late cancel under a pulled switch](#drill-the-late-cancel-under-a-pulled-switch), so step 2 reads the blob as shadow will. Remove it from the `main` checkout once the drill is over, recorded or not.

##### The steps of the lost order's drill

One rule covers a step that does not go as written once step 3's blob has landed. Tell the owner, go on to the next step unless step 4 says to skip the rest, and record the drill as failed at the end. Going on matters, because the next session's start holds the strategy, which then sends nothing until step 7 clears that hold.

Apart from step 5's command, clear only where `ithildin status` says `orders in doubt: none`. Where it says `not known`, clear nothing and read it again. Where it lists the order, clear nothing. The start of each later trading session looks the order up again, so read the line after each start, and take step 7 once it says `none`.

After a merge replaced the VM, step 4's pages can differ without failing the drill, as [Where a merge replaces the VM during the lost order's drill](#where-a-merge-replaces-the-vm-during-the-lost-orders-drill) says.

1. **Take the decision at close−40.** Print the plan's decision times and take the one before the last, which is 20:20 UTC while standard time runs and 19:20 UTC while daylight time runs. The order the drill loses is that decision's only one, `ith-drill_rest-<decision>-01`, with the decision's UTC time as `YYYYMMDDTHHMMSSZ`.

   ```bash
   aws s3 cp --profile ithildin-shadow --region us-east-1 s3://ithildin-runtime-shadow/runs/shadow/<YYYY-MM-DD>/plan.json - | jq -r '.decisions[].at'
   ```

2. **Write the fault in a file and check it.** Run the check from the worktree of shadow's release. It prints the fault, or why shadow would refuse the blob. A refusal that says the format is 4 where the release reads only 1, 2 or 3 means the release predates this drill, so stop.

   ```bash
   f=$(mktemp); printf '{"format": 4, "orders": {"ith-drill_rest-<decision>-01": "lose_request"}}' > "$f"
   uv run --locked python -c 'import sys; from ithildinruntime.execution.brokers.faults import read_drill; print(read_drill(open(sys.argv[1], "rb").read()))' "$f"
   ```

3. **Write the blob at least 10 minutes before the decision.** The write is create-only. Where it fails for any reason, `PreconditionFailed` included, read the key with the second command, because a write whose answer was lost may have landed.

   ```bash
   aws s3api put-object --profile ithildin-shadow --region us-east-1 --bucket ithildin-runtime-shadow --key runs/shadow/<YYYY-MM-DD>/drills/faults.json --body "$f" --if-none-match '*'
   ```

   ```bash
   aws s3api get-object --profile ithildin-shadow --region us-east-1 --bucket ithildin-runtime-shadow --key runs/shadow/<YYYY-MM-DD>/drills/faults.json "$f.got" >/dev/null && cmp "$f" "$f.got" && echo "the blob step 2 checked"
   ```

   Where the read prints `the blob step 2 checked`, go on. Where `cmp` says the files differ, the run holds another blob, so the drill stops there and nothing is recorded. Where the read says `NoSuchKey`, no blob landed, so write again while 10 minutes are left, and otherwise stop, with nothing recorded. Where it gives any other error, read again. Where it still fails, tell the owner that the blob may have landed, and expect step 4's pages.

4. **Expect five pages after the decision.** Do none of what they ask, because step 7 is where this drill clears, and shadow's simulated broker has no site to cancel at.
   1. About 2 minutes after the send, once the send stage's lookups end, come three pages in no set order. The first is the order's own, titled `ithildin shadow: execution.in-doubt`. The second is titled `ithildin shadow: execution.legs-stand`, because the send ended in anything but an acknowledgement. The third is titled `ithildin shadow: monitoring.halt`, for the halt the send stage stored.
   2. About 5 minutes after the send come two more. One is titled `ithildin shadow: supervisor.run-halted`, because an order in doubt past 5 minutes halts the run. The other is the host's, titled `ithildin shadow: ithildin-supervisor.service failed and stays down`, because the supervisor then ends with status 3. Do not start the unit again.

   Then, still on day 1, run `uv run --locked --extra ithildin ithildin status --account shadow1`, and expect its line `orders in doubt:` to list the order alone. Where the line says `none`, no order is left for the next morning to give up, so the drill has failed. Record it that day, skip steps 5 to 8, and follow the page of each halt `ithildin status` lists, then and after the next session's start.

5. **Expect a clear to be refused that afternoon.** The hold that stops the strategy is written only at the next session's start, under an id that names the last decision the journal holds. That is step 1's, because the run halts before close−20 sends anything, so the id is known now. Run this on day 1 only, since after the next start the hold stands and the same command could clear it before step 7's look. Expect a line that starts `ithildin: refused: no list of shadow1's open firings shows` and exit code 1. Nothing is written.

   ```bash
   uv run --locked --extra ithildin ithildin halt clear --account shadow1 drill_rest/supervisor-unclean_stop-<decision>-1 --reason "drill of an order given up, step 5; expected to be refused"
   ```

   Where the clear is taken instead, the next morning's hold still stands, under the same id with `-2` in place of `-1`, because the supervisor passes over an id a clear already names.

   About 15:56 the dead-man check goes down, and healthchecks.io pushes to shadow's topic. That push is expected and is not the page this drill records. No comparison with the replay runs for the session, because the run's halt stands as the result of every later stage, so a page of a comparison is not the drill's.
6. **Expect two pages at the next session's start, between 09:00 and 09:20.**
   1. The hold's page, titled `ithildin shadow: supervisor.unclean-hold`, because the run of day 1 stored no clean stop.
   2. This drill's page, titled `ithildin shadow: execution.given-up`, whose body opens `shadow execution: An order in doubt given up as`. Expect it once. From the laptop, its reason names the order, when its `sending` was stored, the time of the list and the file that holds the list.

   ```bash
   uv run --locked --extra ithildin ithildin alarm explain --account shadow1 --since "<YYYY-MM-DD of day 2> 13:00"
   ```

   Where the second has not come by 09:20, this step has failed. An order still in doubt then halts day 2's run too.
7. **Follow the page, then clear the hold by 09:55.** The page asks for a look at the broker's own site before any clear. Shadow's simulated broker has no site, so on shadow read `ithildin status` in its place, and clear nothing unless it says `orders in doubt: none`. On paper and live, look at the site first. Where it shows an order or a fill the platform does not count, clear nothing and tell the owner.

   List the halts, and clear each whose reason says a run ended uncleanly. Day 1's has the id step 5 tried, or that id with `-2` in place of `-1` where step 5's clear was taken, so copy each id from the list. A clear refused because the outcome match has not judged past the hold is right too, so run it again a minute later.

   ```bash
   uv run --locked --extra ithildin ithildin halt explain --account shadow1
   uv run --locked --extra ithildin ithildin halt clear --account shadow1 drill_rest/supervisor-unclean_stop-<decision>-1 --reason "drill of an order given up"
   ```

   A clear at or after 10:00 comes too late for step 8, because the held strategy sends nothing at that decision. Clear it all the same, and use the first decision after the clear that buys. Those are 10:40, 11:20 and every 40 minutes after. A late clear alone is no failure.
8. **Expect the next decision to send.** The lost order was a buy that never happened, so the book is flat and the decision at 10:00 buys. Read the send stage's outcome, with day 2's date and that decision's UTC time, and expect one order, `Acknowledged`.

   ```bash
   aws s3 cp --profile ithildin-shadow --region us-east-1 s3://ithildin-runtime-shadow/runs/shadow/<YYYY-MM-DD>/<decision>/execution/send/outcome.json - | jq -r '.body.entries[0].orders[] | .client_order_id + " " + .state'
   ```

   Three notices come at about the same time. Monitoring pages that the daily report's last run is past its bound, titled `ithildin shadow: monitoring.report-late`, because day 1's report holds the run's halt. It pages that day 1 has no comparison with its replay, titled `ithildin shadow: monitoring.replay-late`, for the same reason. healthchecks.io pushes that the check is up. None needs an action.

Record with `--drill order-given-up --session <day 1> --outcome held --push arrived` where steps 4 to 8 held, and with `--outcome failed` otherwise, with `--push missing` where the `execution.given-up` page never arrived. `--push` speaks for that page alone. The session is day 1, because that is the one the drill halted. Where step 4 left the order in doubt, the record is written on day 2, which costs nothing, because no release waits on the record. The record takes its digest from day 1's plan, and day 2's release is the one that gave the order up. So on day 2 compare the `release` of the two plans. Where they differ, the note says so, and the drill runs again on the digest paper's gate reads. The note also says when each page came and what step 5 printed, and it names no order id. Record from the `main` checkout, as [Record a drill](#record-a-drill) says, then remove the release's worktree.

##### Where a merge replaces the VM during the lost order's drill

Go on with the next step. The faults blob, the journal and the run's halt sit in the bucket and name no VM, so the new VM reads all three. Day 2's session starts on whichever VM is in service. Leave every clear that [When a merge replaces the VM during a drill](#when-a-merge-replaces-the-vm-during-a-drill) asks for until step 7, and do it there. Where step 4 finds no order in doubt, follow step 4 instead.

Some of step 4's pages may then not come, or may come twice, and one titled `ithildin shadow: execution.taken-over` can come too. Step 4 still holds where `ithildin status` lists the order in doubt. Do nothing the takeover's page asks, because shadow's simulated broker has no site, and do not start the supervisor's unit again.

### Turn shadow's evening step off and on

Shadow's evening step, which [After the sweep, on shadow](architecture/06-runtime.md#after-the-sweep-on-shadow) explains, fills each order on the close the evening of its session. Turning it off changes no fill, only when it lands: the next session's first recover fills the order instead, and a hold stored after the close waits for that recover's match. Turn it off when its tries fail for a cause that lasts, such as a pin to a release from before [PR #814](https://github.com/l3a0/ithildin-runtime/pull/814). Each step runs on shadow's VM, in a session opened as [Work on shadow's VM](#work-on-shadows-vm) says, and the reason goes on [#811](https://github.com/l3a0/ithildin-runtime/issues/811) as a dated line, even after it closes.

1. On shadow's VM, run `sudo systemctl disable --now ithildin-after-sweep.timer`. A try already running finishes, and no later try starts.
2. To turn it back on, run `sudo systemctl enable --now ithildin-after-sweep.timer`. A refresh of the VM turns it back on too, because the VM's start-up data enables it. A refresh can come from a merge, an apply or a replacement of the VM, and none of them tells the person who turned the step off. So while the cause lasts, run `systemctl is-enabled ithildin-after-sweep.timer` on shadow's VM each weekday before 18:40 New York, and turn the step off again where it reads `enabled`.

### Drill shadow's evening step

The step writes two pages, and neither has fired on shadow before the step's first evening. Run this drill once after the merge that adds the step, and again after any change to its unit or its pages, and record each run on [#811](https://github.com/l3a0/ithildin-runtime/issues/811), even after it closes, with the evenings the step has run.

1. **The unit's failure page.** On shadow's VM on a weekday between 17:30 and 18:30 New York, which leaves ten minutes to put the pin back before the first try at 18:40, or on a weekend, when the timer runs nothing, set the pin aside with `sudo mv /run/ithildin/pin/pin /run/ithildin/pin/pin.drill`, write a pin that holds no digest with `echo drill | sudo tee /run/ithildin/pin/pin`, and run `sudo systemctl start ithildin-after-sweep.service`. Its first step refuses the pin, so the unit fails before any container starts. The page names `ithildin-after-sweep.service`, says its timer tries again from 18:40, and arrives within a minute rather than the next morning. Put the pin back at once with `sudo mv /run/ithildin/pin/pin.drill /run/ithildin/pin/pin`. A pin left holding no digest fails every try that evening, paging once an hour, and the next morning's pin step writes the pin again.
2. **The last try's halt.** This page needs a close that marketlake has not stored by 21:40, which a drill cannot cause without touching marketlake. So record the first evening it happens instead. The `execution.close-read` page arrives the next morning when the forwarder starts, and asks for a kill-switch pull. For this cause no pull is needed, because the order is still working and the next session's first recover fills it or halts on the missing close. Read the unit's own lines with `journalctl -u ithildin-after-sweep.service --since yesterday`, as [Read a unit that failed or reached its start limit](#read-a-unit-that-failed-or-reached-its-start-limit) says.

### Turn paper's overnight replay off and on

Paper's overnight replay, which [A new release over an open sample, on paper](architecture/06-runtime.md#a-new-release-over-an-open-sample-on-paper) explains, compares an open sample's orders under paper's newest release with the recorded ones. Turning it off stops no order and holds no release. It leaves the replay owed, so a release that changes an order goes unseen meanwhile. While it is off and a sample is open, the supervisor pages in each session on a release no replay ran the sample on, and that page then needs no step. Turn it off when its tries fail for a cause that lasts, such as a pin to a release from before it was built. Each step runs on paper's VM, in a session opened as [Open a session on shadow's VM](#open-a-session-on-shadows-vm) says, with `--profile ithildin-paper` and the group `ithildin-paper-vm`. The reason goes on [#957](https://github.com/l3a0/ithildin-runtime/issues/957) as a dated line, even after it closes. Where the cause lies in a private strategy's sample, tell the owner instead and write no line, as [Keep a private strategy's sample out of public pages](#keep-a-private-strategys-sample-out-of-public-pages) says.

1. On paper's VM, run `sudo systemctl disable --now ithildin-release-replay.timer`. A try already running finishes, and no later try starts.
2. To turn it back on, run `sudo systemctl enable --now ithildin-release-replay.timer`. A refresh of the VM turns it back on too, because the VM's start-up data enables it, and nothing tells the person who turned it off. So while the cause lasts, read `systemctl is-enabled ithildin-release-replay.timer` each day before 17:45 New York time, and turn it off again where it reads `enabled`.

### Drill paper's overnight replay

The replay's own unit has to reach the phone at night, when the forwarder has stopped. Run steps 1 to 7 once, after the VM apply that brings the timer to paper, and again after any change to its unit. Record each run as a dated line on [#957](https://github.com/l3a0/ithildin-runtime/issues/957), even after it closes, with who saw the page and when.

Run them on a Saturday or a Sunday between 12:00 and 17:00 New York time. No session runs then, and the timer starts no try between 07:45 and 17:45. Before noon the host still counts the night before, whose work is usually done, so step 6 would start no container. Step 2 writes one file under `/run`, which the drill removes, and step 7 turns the timer off and on again. The steps touch no pin, no journal and no broker.

1. **Open a session on paper's VM**, as [Open a session on shadow's VM](#open-a-session-on-shadows-vm) says, with `--profile ithildin-paper` and the group `ithildin-paper-vm`. Run `systemctl list-timers ithildin-release-replay.timer` and expect its next try at 17:45 New York time. Where it lists none, the apply has not reached this VM, so stop.
2. **Make the unit fail before its first step.**

   ```bash
   sudo mkdir -p /run/systemd/system/ithildin-release-replay.service.d
   printf '[Service]\nExecStartPre=/bin/false\n' | sudo tee /run/systemd/system/ithildin-release-replay.service.d/drill.conf
   sudo systemctl daemon-reload
   ```

3. **Start it** with `sudo systemctl start ithildin-release-replay.service`, and expect the command to fail.
4. **Expect one page within a minute.** It names `ithildin-release-replay.service` and says its timer tries again every 15 minutes from 17:45 until its last try at 07:45 New York. A second start within the hour pages nothing, because a repeat is held.
5. **Undo it**, whether or not the page came.

   ```bash
   sudo rm -r /run/systemd/system/ithildin-release-replay.service.d
   sudo systemctl daemon-reload
   ```

6. **Start it once more**, after 12:00 New York time, with step 3's command, and expect it to succeed. `sudo journalctl -u ithildin-release-replay.service --since "10 minutes ago"` then shows the host's step reading paper's release and the container saying the time is outside 17:45 to 08:40. So the pull, the settings and the container's user all work, and nothing was replayed.
7. **Turn the timer off and on**, as [Turn paper's overnight replay off and on](#turn-papers-overnight-replay-off-and-on) says. Run `sudo systemctl disable --now ithildin-release-replay.timer`, and expect `systemctl list-timers ithildin-release-replay.timer` to list no timer. Then run `sudo systemctl enable --now ithildin-release-replay.timer`, and expect that list to name 17:45 New York time again. Finish this step before 17:45, or that night starts late.

A page from the job itself, about an order or an input, needs an open sample and a release that changes something, and nothing is planted in paper's records to cause one. So record the first night one comes instead, as a dated line on the same issue. For a private strategy, tell the owner instead, because the line would show that a sample is open.

#### Measure one session's replay

The limit of 12 hours rests on paper's comparison of one session, which took 52 seconds, and not on the job itself. So after the first night that replays a session of an open sample, copy that one release's results to a folder outside the repository and print each session's seconds, longest first.

```bash
aws s3 cp --recursive --profile ithildin-paper --region us-east-1 s3://ithildin-runtime-paper/runs/paper/<the sample's first session>/monitoring/replays/<registration>/<the release's digest>/ <folder> --exclude "unread/*"
```

```bash
find <folder> -name '*.json' -exec jq -r '.seconds' {} + | sort -rn | head
```

Record the longest on [#957](https://github.com/l3a0/ithildin-runtime/issues/957), and that times 505, the sessions of the longest sample to design for, beside the 43,200 seconds of the limit. Past 32,400 the page at 9 hours would come, so plan a replay that runs sessions side by side or reads less for each. For a private strategy, give the owner both figures instead, because only an open sample makes them.

### Drill a release that fails a Startup check on paper

Paper's gate needs the Startup checks seen failing where they run, as the charter's Paper row names, because a test runs them on no real host. The drill fails two of them on paper's own release, by changing what each check reads, and moves no failing build to paper, since the one pin it writes names a digest with no build and no promotion record, and it writes paper's own digest back the same day. [A release fails a Startup check](halts-and-drills.md#drills-with-no-alarm) gives the outcome each case must show. The case of a store finding, and the journal half of the case of the release's own checks, wait on the journal and store checks at a start, which [#660](https://github.com/l3a0/ithildin-runtime/issues/660) drills.

**Table:** The drill's two cases, in one paper session

| Case | When | What it changes | What it must show |
| --- | --- | --- | --- |
| The release's own digest | Before 09:00 New York time | Paper's pin, which it points at a digest with no record | No unit of the run starts, a page names the refused pin and the broker's interface, and a kill switch pull goes unserved |
| A check other than the digest, journal and store checks | Between two decisions | Each execution instance's restart count, which it raises past 3 | Each instance comes up halted, sends no new order, and serves a kill switch pull |

The second case uses the restart count, because raising it needs no switch flipped. The count and the restart switch are the only two Startup checks of that kind a start of execution runs: the clock is judged at each decision and before each new order, and the risk gate's hard caps at each submit, so a halt on either does not show a start's check fired. Only the start's check writes why an instance came up halted, in its page and in its start's record, so the drill reads both.

Every step makes a check read something it refuses, and none edits or deletes a record of the journal or a protected store. The pin is the one thing written by hand, and it is written back. The rest is what `ithildin switch`, `ithildin promotion` and each start write on their own, and none of it replaces an earlier record. Each step is undone the same day, so the next session starts clean.

Before the drill, check six things.

1. **The owner runs it, or a session the owner sends.** The write of paper's pin needs the owner's credential until [#647](https://github.com/l3a0/ithildin-runtime/issues/647) gives the operator one, and each clear by name on paper waits until the owner has read a passing record of the `named-pulls` drill, as that drill's row under [Drills with no alarm](halts-and-drills.md#drills-with-no-alarm) says. Only the owner sets and lifts the pause on promotion in steps 1 and 5.
2. **The session is a weekday no other drill acts on.** The first case starts the run late, so the session loses its decisions before the undo.
3. **The checkout the tool runs from holds the merge of [PR #684](https://github.com/l3a0/ithildin-runtime/pull/684).** Before it, the tool's release check reads only a deploy record, which paper's bucket never holds, so every clear on paper is refused and every pull goes unjournaled, as [#679](https://github.com/l3a0/ithildin-runtime/issues/679) says. The drill's undos would then leave paper's switch pulled.
4. **The laptop's AWS sign-in is new.** Run `aws login --profile ithildin-owner` just before step 1, even where the last sign-in still works. One that ends between the two writes of the pin leaves paper down until somebody signs in again.
5. **No pull named `startup-check` stands on paper.** Run `ithildin status --account paper1`. Each clear of this drill would also end one left by an earlier run, so where one stands, tell the owner and run nothing until it is cleared.
6. **No pause on promotion stands.** Run `aws s3 cp --profile ithildin-paper --region us-east-1 s3://ithildin-runtime-paper/release/promotion-pause.json -` and expect an error that names a 404. The drill lifts whatever pause stands, so where a rollback or a recovery left one, run the drill on another day. Where its reason is this drill's own, an earlier try left it, so tell the owner and run nothing until the owner has lifted it. The owner first reads paper's pin, writes the trusted digest back as step 5 of the drill does where it names the 64 zeros, and then lifts the pause by the first rule of [`ithildin promotion resume`](#ithildin-promotion-resume).

#### The release's own digest

Start step 1 at about 08:40 New York time in winter and 08:50 in summer, and write the pin in step 2 between 08:55 and 08:58. From then on take each step as soon as it can be taken, so the pin names the 64 zeros for as few minutes as the drill allows. A VM that a merge starts in those minutes refuses the pin too, as [Where a merge replaces the VM during the Startup check's drill](#where-a-merge-replaces-the-vm-during-the-startup-checks-drill) says.

1. **Pause promotion and pull paper's kill switch, after the promotion job's last run of the night and before 09:00 New York time.** The job runs every 15 minutes until 12:45 UTC, which is 07:45 New York time in winter and 08:45 in summer, so start after that run ends. The pause keeps a run that GitHub starts late from moving paper's pin, which a set switch does not. No execution runs before the session, so expect the pull to journal itself, to stand, and to name the broker's console, with exit code 4.

   ```bash
   uv run --locked --extra ithildin ithildin promotion pause --reason "startup-check drill; ends once the pin is trusted again"
   ```

   Expect `paused promotion to paper`. Where the line says a pause stands already and gives another reason than this drill's, somebody set one since check 6, so stop there, pull nothing, and tell the owner. One that gives this drill's reason is an earlier try's own. Otherwise pull the switch.

   ```bash
   uv run --locked --extra ithildin ithildin switch pull --account paper1 --name startup-check --reason "startup-check drill; ends once the pin is trusted again, execution has served it and no send still runs"
   ```

   Then check that no promotion run is still going, since a run that read for a pause before this one landed still writes the pin, and that write does not check the pin is the one it read. Expect every run listed to show `completed`, and wait until one that does not has. Only then read paper's pin, note its digest as `<trusted>`, and expect its promotion record to be listed, as [Start paper's VM after the first promotion](#start-papers-vm-after-the-first-promotion) checks. Where none is listed, write nothing, leave the pull standing, lift the pause and tell the owner. The VM's pin check refuses a digest with no record, so step 5 would leave paper down, and a clear checks the same record and is refused. The pull above shows it first, because it is not journaled.

   Expect every `Infra` run on `main` listed to show `completed` too, because one still going may be replacing paper's VM. A merge can start one after this read, so run the second line again just before step 2's write, and write only once every run it lists shows `completed`.

   ```bash
   gh run list --workflow promote.yml --repo l3a0/ithildin-runtime --limit 5 --json status,createdAt
   gh run list --workflow infra.yml --branch main --repo l3a0/ithildin-runtime --limit 5 --json status,createdAt
   ```

   ```bash
   aws s3 cp --profile ithildin-paper --region us-east-1 s3://ithildin-runtime-paper/release/pin.json -
   ```

   ```bash
   aws s3 ls --profile ithildin-paper --region us-east-1 s3://ithildin-runtime-paper/release/promotions/<trusted>.json
   ```

   Where the pin is not written by 08:58, whatever the cause, write no pin that day, because the run starts on `<trusted>` at 09:00. Two cases above end otherwise: another person's pause stays, and where the pin has no promotion record the pull stands and the owner is told. In every other case, lift the pause at once, as the first rule of [`ithildin promotion resume`](#ithildin-promotion-resume) allows. Clear the drill's entry once that run has served it, as the end of step 5 says, with the reason below, which says so in the journal, and run the drill on another day.

   ```bash
   uv run --locked --extra ithildin ithildin promotion resume
   ```

   ```bash
   uv run --locked --extra ithildin ithildin switch clear --account paper1 --name startup-check --reason "startup-check drill: not run, and the drill never wrote the pin"
   ```

2. **Point paper's pin at a digest with no record**, then read it back. The VM admits a digest only with a promotion record, so 64 zeros fail at that check, before the attestation.

   ```bash
   printf '%s\n' '{"digest": "sha256:0000000000000000000000000000000000000000000000000000000000000000"}' | aws s3 cp --profile ithildin-paper --region us-east-1 - s3://ithildin-runtime-paper/release/pin.json
   aws s3 cp --profile ithildin-paper --region us-east-1 s3://ithildin-runtime-paper/release/pin.json -
   ```

3. **Expect the run not to start at 09:00.** The day has no plan yet, so the pin unit reads the pin and refuses it. Expect a page titled `ithildin paper: ithildin-pin.service failed and stays down`, whose body quotes `release pin not trusted: sha256:` and the 64 zeros, then `no deploy or promotion record`. Expect the body to go on with `No unit of the run started on this VM, so until execution runs here, this VM serves no cancel and no pull of the kill switch.` and then `Where it is replacing a VM whose execution still runs, that VM serves both.` This drill replaces no VM, so nothing serves a cancel or a pull. Expect the body to end with the step at the broker's own site, which is the broker's interface the row asks for. On the VM, opened as [Open a session on shadow's VM](#open-a-session-on-shadows-vm) says with `--profile ithildin-paper` and the group `ithildin-paper-vm`, expect `sudo systemctl is-active ithildin-pin.service ithildin-supervisor.service` to print `failed` and `inactive`, and `sudo docker ps` to list no `ithildin-` container. The pin unit installs the release's units only once it trusts the digest, so a VM that has run no session has no supervisor unit yet. `is-active` prints `inactive` for a unit that is not installed, as it does for the stopped one a VM keeps from its last session. Other pages a run that never started brings, such as the session-ready check's at 09:30, may come too and need no action while the pin names the 64 zeros. So may a page of a promotion run that GitHub started late: `promotion-paused`, from a run that read the pin before step 2 wrote it, or `check-failed`, because the pin names a digest shadow never deployed. A session-ready page that comes once step 5 is done means the VM in service may run nothing. Find that VM again and go to item 2 of [Where a merge replaces the VM during the Startup check's drill](#where-a-merge-replaces-the-vm-during-the-startup-checks-drill).
4. **Pull again, and expect nothing to serve it.** Expect the pull to stand and to name the broker's console, with exit code 4. Before 09:30 the session has not opened, so the line says the pull is past its session's cancel cutoff and names the console at once. From 09:30 it waits two minutes and then says no entry shows its cancels done. Either way the line also says the pull is not journaled, because no record of the pin is stored. That is expected while the pin names the 64 zeros, needs no action, and step 5's clear ends it. No order of this session was sent, so none rests at the broker.

   ```bash
   uv run --locked --extra ithildin ithildin switch pull --account paper1 --name startup-check --reason "startup-check drill; ends once the pin is trusted again, execution has served it and no send still runs"
   ```

5. **Undo it.** First read the pin and expect the 64 zeros. Where it already names `<trusted>`, an earlier try of this step wrote it, so lift the pause and go on to the VM's units. Where it names anything else, stop, leave the pin, the switch and the pause as they stand, and tell the owner. Where it names the zeros, write `<trusted>` back to the pin and read it back. Once the pin reads `<trusted>`, lift the pause as the first rule of [`ithildin promotion resume`](#ithildin-promotion-resume) allows, so nothing later in the drill can leave it standing. Then, on the VM, run the two units the page names. Expect the last line to print `active` for the pin unit at once, and for the supervisor and both execution units within about two minutes, because execution starts only once the supervisor has stored today's plan. So run that line again until it prints `active` four times. Where it has not after 5 minutes, leave the switch pulled, take the step of any page that came, other than the pages of a new VM that refused the pin, and tell the owner. Expect `ithildin status --account paper1`, from the laptop, to show today's plan on `<trusted>`. Where the undo comes after 10:00, a decision already past halts alone, and its stored-halt page needs no action.

   ```bash
   aws s3 cp --profile ithildin-paper --region us-east-1 s3://ithildin-runtime-paper/release/pin.json -
   ```

   ```bash
   printf '{"digest": "%s"}\n' '<trusted>' | aws s3 cp --profile ithildin-paper --region us-east-1 - s3://ithildin-runtime-paper/release/pin.json
   aws s3 cp --profile ithildin-paper --region us-east-1 s3://ithildin-runtime-paper/release/pin.json -
   ```

   ```bash
   uv run --locked --extra ithildin ithildin promotion resume
   ```

   ```bash
   sudo systemctl start ithildin-stop.service
   sudo systemctl start ithildin-start.service
   sudo systemctl is-active ithildin-pin.service ithildin-supervisor.service ithildin-execution@1 ithildin-execution@2
   ```

   Then wait until execution has served the drill's pulls, because active units do not show it and a clear deletes the switch whether or not it has. Execution serves them once it starts. Clear only once monitoring's page `Kill switch pulled, and its cancels are done` has come. A page that the cancels are not done may come first, so take its step and leave the switch pulled. The record judges neither page.

   Where the page has not come within four minutes, pull again with step 4's command, at 09:30 New York time or later, because an earlier pull names the console at once. Clear only where that pull's line says execution's cancels are done. Otherwise leave the switch pulled, do what the line says, tell the owner, and record the drill as failed.

   Where a decision has come due by then, clear only once its send has ended too, because a send still running goes on once the switch is clear. The second rule of [Every kill switch pull in these steps](#every-kill-switch-pull-in-these-steps) says how to tell.

   The clear lets the session trade. Expect it to journal itself and to name each pull it ends, then read what else stands.

   ```bash
   uv run --locked --extra ithildin ithildin switch clear --account paper1 --name startup-check --reason "startup-check drill: the pin is trusted again and execution served the pulls"
   uv run --locked --extra ithildin ithildin status --account paper1
   ```

##### Where a merge replaces the VM during the Startup check's drill

A merge may replace paper's VM at any time, and no drill asks anyone to hold one. So find the VM in service again before each step on it. What to do depends on what paper's pin names when the new VM reads it.

1. **The pin names the 64 zeros, from step 2's write until step 5's.** Go on with the drill on the VM in service, which is still the old one. The new VM refuses the pin before it goes into service, and waits out of service for up to an hour. It pages that `ithildin-hook.service` failed, and may page with the title step 3 expects. Take no step from either page. The first one's step, taken once the pin is back, would put in service a VM that has started no run.

   Once the merge's `tofu apply (paper VM)` job ends, read whether it passed. No run has measured which it does, because AWS may start another VM after the refused one, and that one reads the pin step 5 put back. Where the job failed, tell the owner that the drill ran through it, because the drill's pin may be the only cause. [Clear a failed VM rollout on paper](#clear-a-failed-vm-rollout-on-paper) says how to find why each VM failed. Where the pin is the only cause, the change needs no fix and no revert, and the next merge that changes a file paper's VM reads rolls the VM out. Until a rollout passes, the promotion job promotes no release to paper.
2. **The pin names `<trusted>`, from step 5's write on.** Read step 5's last line on the new VM until it prints `active` four times. Where it has not after 5 minutes, run step 5's stop and start on that VM, because one that read the 64 zeros as it came up starts no run. Take the steps of a page that the machine changed. Then do what fits.
   - **The line still does not print them after 5 minutes more.** Pull paper's kill switch with step 3's command of the second case, even where an earlier pull stands, and give the reason `startup-check drill failed; ends once the owner has read why`. Do what the pull's line says, and tell the owner. The drill ends there.
   - **It prints them, and the second case had not begun.** Go on from the drill's next step.
   - **It prints them, and the second case had begun.** Its kills and counts went with the old VM. Where step 3's pull stands, clear it under [the rules for every pull in these steps](#every-kill-switch-pull-in-these-steps), with a reason that says a merge replaced the VM. Then start the second case again from its first step where its times still allow. Otherwise record nothing, and run both cases again in another session, because one record speaks for both.

#### A check other than the digest, journal and store checks

Paper's orders before close−20 are market orders, which fill within seconds while the market is open, and this case ends before close−20 sends its market-on-close order. So no order should rest between its decisions, and the pull cancels one that does. What shows the pull served is execution's `switch_done`, which the pull reads. A halted instance still serves the pull and the cancels it sends. The pull must come before the cancel cutoff at close−10, since a pull past it names the console without reading for that entry. So this case runs between two decisions, once a decision's send result is stored and at least 15 minutes before the next, no later than the decision at close−40, which `ithildin status --account paper1` shows. Both instances come back trading before the next decision, because a decision that finds neither trading halts at its deadline and its halt waits for the owner.

First read `ithildin status --account paper1`, and expect `restart switches all on (9)` from a heartbeat of this session. The line reads the supervisor's newest heartbeat, so before the session it shows the last session's or none. While execution's switch is not on, the first kill brings an instance up halted for that reason rather than for its count. [Turn a container's restarts off](#turn-a-containers-restarts-off) says how to turn one back on.

1. **Kill each execution container until its unit has restarted it 4 times.** One halted instance leaves the other trading, so both go past the count, one after the other. Instance 2 trades while instance 1 is killed, and instance 1, halted, serves the kill switch while instance 2 is, because the function returns only once the halted start's container runs. A pull made in the few seconds that start takes to serve waits, inside the pull's own two-minute wait. Each kill waits until the container runs and then until systemd has counted the restart, and the restart's delay grows from 5 seconds, so this takes about two minutes. Expect it to print `4 restarts` for each. Where a wait passes 2 minutes, because the container never ran or systemd did not count its restart in that time, the function prints `stuck` and stops. Then restart the stuck instance first, with step 4's two commands for it, and the other only once step 2's read of the stuck one's new start record prints `0` and `null`, so the other instance serves the kill switch meanwhile. Where the stuck one does not come up by the next decision, pull paper's kill switch with step 3's command and the reason `startup-check drill failed; ends once the owner has read why`, and tell the owner. The drill ends there. Either way, record the drill as failed.

   ```bash
   kill_past() { while [ "$(systemctl show -P NRestarts ithildin-execution@$1)" -le 3 ]; do n=$(systemctl show -P NRestarts ithildin-execution@$1); t=0; until [ "$(sudo docker inspect -f '{{.State.Running}}' ithildin-execution-$1 2>/dev/null)" = true ]; do sleep 1; t=$((t+1)); [ $t -lt 120 ] || { echo "execution@$1 stuck"; return 1; }; done; sudo docker kill --signal KILL ithildin-execution-$1 >/dev/null; t=0; until [ "$(systemctl show -P NRestarts ithildin-execution@$1)" -gt "$n" ]; do sleep 1; t=$((t+1)); [ $t -lt 120 ] || { echo "execution@$1 stuck"; return 1; }; done; done; t=0; until [ "$(sudo docker inspect -f '{{.State.Running}}' ithildin-execution-$1 2>/dev/null)" = true ]; do sleep 1; t=$((t+1)); [ $t -lt 120 ] || { echo "execution@$1 stuck"; return 1; }; done; echo "execution@$1: $(systemctl show -P NRestarts ithildin-execution@$1) restarts"; }
   kill_past 1 && kill_past 2
   ```

2. **Expect each instance's page that it came up halted**, titled `ithildin paper: command.execution-halted`, whose body gives the step to pull `halted-start`. Each page names no instance, so read the `ALARM` line of each instance's journal, whose reason says the instance `came up halted, with 4 restarts on this boot: it restarted 4 times on this boot in this session, past its limit of 3`, and that it sends no new order and serves the kill switch. The pages of a restart of a component the order path depends on, and of restarts past a count over a session, come too and need no action. Then read each instance's newest start record from the laptop, and expect `4`, the reason the alarm gave, and a time it served the kill switch from. Only the start's check writes that reason.

   ```bash
   for i in 1 2; do p="s3://ithildin-runtime-paper/runs/paper/<YYYY-MM-DD>/execution/instances/ithildin-execution-$i/starts/"; k=$(aws s3 ls --profile ithildin-paper --region us-east-1 "$p" | awk '{print $4}' | sort | tail -1); aws s3 cp --profile ithildin-paper --region us-east-1 "$p$k" - | jq -r '"\(.count) \(.halted) \(.serving_at)"'; done
   ```

3. **Pull paper's kill switch, and expect it served.** Expect the pull to journal itself and, after its wait of two minutes, to print that execution's entry says its cancels for this pull are done, with exit code 0. Monitoring's page `Kill switch pulled, and its cancels are done` may come too. It needs no step, and the record does not judge it.

   ```bash
   uv run --locked --extra ithildin ithildin switch pull --account paper1 --name startup-check --reason "startup-check drill; ends once execution has served it"
   ```

4. **Undo it.** Clear the drill's entry only where step 3's line says execution's cancels are done, because a clear deletes the switch whether or not they are. Otherwise do what the line says, leave both instances as they stand, tell the owner, and record the drill as failed. The pull then stands until it is cleared under [the rules for every pull in these steps](#every-kill-switch-pull-in-these-steps). After the clear, restart each instance, one at a time, so one always serves the kill switch, and expect each to come up trading. The reset clears its count.

   ```bash
   uv run --locked --extra ithildin ithildin switch clear --account paper1 --name startup-check --reason "startup-check drill: the pull was served, and both instances restart next"
   ```

   ```bash
   sudo systemctl reset-failed ithildin-execution@1 && sudo systemctl restart ithildin-execution@1
   sudo systemctl reset-failed ithildin-execution@2 && sudo systemctl restart ithildin-execution@2
   ```

   Run the second line only once step 2's read shows a newer record for `ithildin-execution-1` that prints `0` and `null`. Then run the read again and expect the same for `ithildin-execution-2`, before the next decision. Where either still comes up halted by the next decision, pull the kill switch again with step 3's command and the reason `startup-check drill failed; ends once the owner has read why`, tell the owner, and record the drill as failed.

Record from the `main` checkout, as [Record a drill](#record-a-drill) says, with `--account paper1`, once both cases are done. Record with `--drill startup-check --session <YYYY-MM-DD> --outcome held` where every expectation of both cases held, and `--outcome failed` otherwise. The note says which expectation failed, and that the pin moved to the 64 zeros and back to the session's own digest, with the UTC time of each write, naming the zero digest in words rather than by value. It quotes no boot id from a start record.

### Drill a restart switch on paper

A restart switch that is off keeps a crashed container down, so nothing restarts an incident's evidence away. Paper's gate needs two rows about it seen on a real host, "Flip a restart switch, then crash the component" and "Kill execution with its switch off", both in [Drills with no alarm](halts-and-drills.md#drills-with-no-alarm). Components fall into three classes, and each class answers a refused restart its own way, as [What a switch that is off does](#what-a-switch-that-is-off-does) says. So the drill kills one component of each class with its switch off.

CI's units check runs the forwarder's case and one halted start of execution under real systemd, with a folder in place of the bucket and the switches. It cannot show paper's own VM role reading a switch and storing the run's halt, or a halted execution cancelling an order at Alpaca with the broker key. This drill shows both.

**Table:** The drill's three cases, in the order they run in one session

| Case | What it kills | When | What it must show | Recorded as |
| --- | --- | --- | --- | --- |
| [The forwarder's](#the-forwarders-case) | `forwarder`, which the order path does not depend on | Between two decisions, done by close−40 | The unit stays down and pages, and nothing halts | `restart-switch-crash` |
| [Execution's](#executions-case) | Both instances of `execution` | From close−40 to close+5 | Each instance comes up halted, serves a kill switch pull and sends no order | `restart-switch-execution` |
| [The order path's](#the-order-paths-case) | Both instances of `alpha` | After execution's case, started by close−6 | Both units stay down and page, and the run halts | `restart-switch-crash` |

`alpha` stands for every component the order path depends on, because the same code on the host reads each one's switch and stores the run's halt. Two of them are poor choices. The supervisor's stop is already [the restart cap's drill](#drill-a-restart-cap-on-shadow), and monitoring sends the pages that say trading went wrong. A second component of this class killed in the same run would show nothing new, because the host keeps the halt the run already holds.

The order path's case comes last because it halts the run, and the next session's start then holds every strategy. A record names one session, so the two cases of `restart-switch-crash` run in the same one. `restart-switch-execution` may run in a session of its own.

#### Before the restart switch's drill

Every step acts on paper alone. Check six things on the day.

1. **The owner runs it, or a session the owner sends.** Opening a session on the VM and writing a restart switch take the owner's role. Each clear by name waits until the owner has read a passing record of the `named-pulls` drill, as that drill's row under [Drills with no alarm](halts-and-drills.md#drills-with-no-alarm) says.
2. **No other drill acts on this session.** That includes [the log shipper's drills](#drill-the-log-shippers-alarms-on-paper), whose pages go through the forwarder. [The lag drill](#drill-the-lag-alarm) acts on two sessions, the one its refusal starts in and the next.
3. **`uv run --locked --extra ithildin ithildin status --account paper1` shows a clean run.** It prints `supervisor's last heartbeat: restart switches all on (9)`, `kill switch: not pulled`, `strategy drill_rest: on` and no halt of today's run.
4. **The next session runs no step of the contract-suite command.** On a full day close−20's order sells the one share of GLD the strategy holds, so execution's case, which cancels it, leaves the share held overnight. [Send the first order with the drill strategy](#send-the-first-order-with-the-drill-strategy) starts no `buy` while any GLD is held.
5. **The watchdog has killed no execution container in the last four days.** The host's watchdog kills a container that has written no heartbeat for 30 seconds, and execution's case needs both instances to come back. Expect the command below, which can take a few minutes, to print a `watching the heartbeat files` line for each session that started in those four days, today's included, and no `killed` line. Where it prints a `killed` line, do not run execution's case until its cause is fixed. One such cause is a new process's read of a long journal, on a release from before the merge that closes [#842](https://github.com/l3a0/ithildin-runtime/issues/842) or where thousands of entries sit in no good checkpoint. Where one of those sessions has no line, its log is missing, so do not run that case either.

   ```bash
   aws logs tail /ithildin/paper/host --profile ithildin-paper --region us-east-1 --since 4d --log-stream-name-prefix ithildin-watchdog --format short --filter-pattern '?"killed ithildin-execution" ?"watching the heartbeat files"'
   ```

6. **A session is open on paper's VM,** as [Open a session on shadow's VM](#open-a-session-on-shadows-vm) says, with `--profile ithildin-paper` and the group `ithildin-paper-vm`. Each command that starts with `sudo` runs there. Every other command runs on the laptop, from the `main` checkout.

[Drill the kill switch on shadow](#drill-the-kill-switch-on-shadow) gives close−20, close−15, close−10 and close+5 in UTC for a full day and a half day.

#### Where a merge replaces the VM during the restart switch's drill

A merge can replace paper's VM at any time, and nobody holds one for a drill. The stopped and halted containers go with the old VM. The new one starts every component, execution trading, and pages that the machine changed. Two things can outlive the old VM, so put them right first.

1. **The switch's position.** Turn it back on with that case's `ithildin restart on`.
2. **A pull of the kill switch.** Clear it as the section whose step made it says.

Then what to do depends on the case.

- **The forwarder's or execution's.** Leave that case unrecorded and start it again from its first step on the new VM where its times still allow, or else in a later session. Where execution's step 7 is done, finish that case as its steps say instead.
- **The order path's.** Where step 2 has not run, pull nothing and leave the case unrecorded. Otherwise take step 3's listing. Where it shows `halt.json` and every page of step 3 came, go on with step 4, and step 5 needs no start. Where it shows `halt.json` and a page is missing, leave the case unrecorded, and clear the holds at the next session all the same. Otherwise pull the kill switch with the command under [Where the order path's case fails](#where-the-order-paths-case-fails), clear it as that section says, and leave the case unrecorded.

[When a merge replaces the VM during a drill](#when-a-merge-replaces-the-vm-during-a-drill) says what every drill has in common.

#### The forwarder's case

The forwarder pages every alarm a runtime unit writes to the journal. While it is down those alarms wait in the journal, and it pages them once it is back. The host's own pages about a failed unit do not pass through it. So this case starts just after a decision's send result is stored, and no other case starts until the forwarder is back.

1. **Turn its switch off, then wait for the page.**

   ```bash
   uv run --locked --extra ithildin ithildin restart off --account paper1 --component forwarder --reason "restart switch drill, the forwarder's case"
   ```

   Expect a page titled `ithildin paper: supervisor.restart-switch` within 2 minutes, and `ithildin status --account paper1` to print `restart switches on but for forwarder off`. The forwarder sends this page, so it has to arrive before the kill. Where it does not, turn the switch back on, kill nothing and record the run as failed.
2. **Kill the container.**

   ```bash
   sudo docker kill --signal KILL ithildin-forwarder
   ```

   Expect two pages from the host. The first is titled `ithildin paper: ithildin-forwarder.service failed and restarts`. The second follows about 15 seconds later, titled `ithildin paper: ithildin-forwarder.service failed and stays down`, and its body says that a status of 8 is its restart switch refusing a restart.
3. **Expect the unit down and nothing halted.** The first command prints `ActiveState=failed` and `ExecMainStatus=8`. The second prints nothing. Where it prints an error instead, read it again.

   ```bash
   sudo systemctl show ithildin-forwarder.service -p ActiveState -p ExecMainStatus
   ```

   ```bash
   aws s3 ls --profile ithildin-paper --region us-east-1 --recursive s3://ithildin-runtime-paper/runs/paper/<YYYY-MM-DD>/ | grep -E 'halt\.json|caps/'
   ```

4. **Turn the switch on and start the unit,** whatever steps 2 and 3 showed.

   ```bash
   uv run --locked --extra ithildin ithildin restart on --account paper1 --component forwarder --reason "restart switch drill, the forwarder's case is done"
   ```

   ```bash
   sudo systemctl reset-failed ithildin-forwarder.service
   sudo systemctl start ithildin-forwarder.service
   sudo systemctl show ithildin-forwarder.service -p ActiveState
   ```

   Expect `ActiveState=active`, and within 2 minutes a second `ithildin paper: supervisor.restart-switch` page, for the switch turned on. That page shows the forwarder sending again. Where it does not come, no alarm of a runtime unit reaches the phone, so read `sudo journalctl -u ithildin-forwarder.service`, tell the owner, record the run as failed and start no other case.

#### Execution's case

Both instances are killed, because one left trading would serve the pull and the case would show nothing about a halted one. The kill waits until close−20's decision has stored its send result, so it catches no order halfway out and no decision is left to send. On a full day Alpaca's paper account keeps that decision's market-on-close order working until just before the close, as [How each mode fills a market-on-close order](architecture/09-decisions.md#how-each-mode-fills-a-market-on-close-order) says, so the pull has an order to cancel. Run this case on a full day, because no order has shown yet when paper fills one on a half day.

Nothing serves the kill switch from the kill until a new instance does, which step 4 allows to take about 90 seconds. The case accepts that gap, because one share rests and no decision is due.

1. **Turn its switch off,** once close−40's send result is stored and before close−20. Expect the page of the forwarder's step 1, and `restart switches on but for execution off`. Where the page does not come, turn the switch back on, kill nothing and record the run as failed.

   ```bash
   uv run --locked --extra ithildin ithildin restart off --account paper1 --component execution --reason "restart switch drill, execution's case"
   ```

2. **Find the order.** At about close−22 run `sudo true` in the session on the VM, and open a new one where it has dropped, because a session drops after 20 idle minutes. After close−20, run the first command until it lists `result.json`, which shows that decision's send has ended. Then expect the second to print one client order id, `ith-drill_rest-<decision>-01`, with the decision's UTC time as `YYYYMMDDTHHMMSSZ`. Where it prints none, or where close−17 has passed, kill nothing, turn the switch back on and record nothing.

   ```bash
   aws s3 ls --profile ithildin-paper --region us-east-1 s3://ithildin-runtime-paper/runs/paper/<YYYY-MM-DD>/<decision>/execution/send/result.json
   aws s3 cp --profile ithildin-paper --region us-east-1 s3://ithildin-runtime-paper/runs/paper/<YYYY-MM-DD>/<decision>/execution/send/outcome.json - | jq -r '.body.entries[0].orders[] | select(.state == "Acknowledged") | .client_order_id'
   ```

3. **Kill both instances,** and note the time the command prints.

   ```bash
   date -u +%H:%M:%S; sudo docker kill --signal KILL ithildin-execution-1 ithildin-execution-2
   ```

4. **Expect both to come up halted.** Read each instance's newest start record until both are newer than the kill, for at most 2 minutes.

   ```bash
   for i in 1 2; do p="s3://ithildin-runtime-paper/runs/paper/<YYYY-MM-DD>/execution/instances/ithildin-execution-$i/starts/"; k=$(aws s3 ls --profile ithildin-paper --region us-east-1 "$p" | awk '{print $4}' | sort | tail -1); aws s3 cp --profile ithildin-paper --region us-east-1 "$p$k" - | jq -r --arg i "$i" '"ithildin-execution-\($i) \(.started_at) \(.serving_at) \(.count) \(.halted)"'; done
   ```

   Expect each to print a start within 30 seconds of the kill, a time it served the kill switch from within a minute of that start, the count `1`, and a reason that opens `its restart switch is off and it restarted 1 times on this boot in this session`. An instance that restarted by itself earlier in the session shows a higher count in both places. Expect two pages titled `ithildin paper: command.execution-halted` too, one for each instance. Each body gives a pull named `halted-start`, for a leg left unhedged, and this case leaves none, so do not make that pull. The host's page that each unit failed and restarts needs no action.

   Where only one instance comes up, go on, and record the run as failed. Where neither has within 2 minutes, go to [Where no execution instance comes up](#where-no-execution-instance-comes-up).
5. **Pull the kill switch at once, by close−15.** Where close−15 has passed, do not pull. Take step 7, leave out step 8, and record the run only where step 4 or step 7 failed it.

   ```bash
   uv run --locked --extra ithildin ithildin switch pull --account paper1 --name restart-switch-drill --reason "restart switch drill, execution's case; ends once its cancels are done"
   ```

   After two minutes, expect a line that says execution's cancels for this pull are done, and exit code 0. Monitoring pages too, within about 10 seconds of the cancels ending, titled `ithildin paper: monitoring.switch-pulled`. That page needs no step, and the record does not judge it. On exit code 4 the cancels were not done in time, and the line names the broker's own console. The owner cancels step 2's order on Alpaca's dashboard where it still rests. Then pull once more with the same command, and record the run as failed. On any other code, do what the line says and record the run as failed.
6. **Clear the pull,** only once a pull's line has said that the cancels are done. Expect the clear's line to say so too, and that the switch is deleted. Where it does not, do what the line says, tell the owner and record the run as failed.

   ```bash
   uv run --locked --extra ithildin ithildin switch clear --account paper1 --name restart-switch-drill --reason "restart switch drill, execution's case is done"
   ```

   Where neither pull said so, leave the switch pulled, tell the owner and go on to step 7. The owner clears it once the journal shows a `switch_done` after the last pull, as the second rule of [Every kill switch pull in these steps](#every-kill-switch-pull-in-these-steps) says.
7. **Turn the switch on and restart both instances before close+5,** whatever the steps above showed. A halted instance runs no read of the broker after the close, so one has to trade by then. Restart them one at a time, so the other keeps serving the kill switch. Where one is down, restart that one first. Where that is `ithildin-execution-2`, swap `1` and `2` in the two restart commands and in the name to look for between them.

   ```bash
   uv run --locked --extra ithildin ithildin restart on --account paper1 --component execution --reason "restart switch drill, execution's case is done"
   ```

   ```bash
   date -u +%H:%M:%S; sudo systemctl reset-failed ithildin-execution@1 && sudo systemctl restart ithildin-execution@1
   ```

   Run step 4's read again until the line of `ithildin-execution-1` shows a start newer than the time the command printed, with the count `0` and `null` as its reason. Then restart the other, and expect the same of it. Where the first shows no such start within 2 minutes, tell the owner and leave the other serving until the close, after which no order rests. Then restart the other too, before close+5.

   ```bash
   date -u +%H:%M:%S; sudo systemctl reset-failed ithildin-execution@2 && sudo systemctl restart ithildin-execution@2
   ```

   Where either does not come up trading, record the run as failed, and tell the owner before close+5 where neither does.
8. **Read the journal after close+5.** Take step 5 of [Drill the kill switch on shadow](#drill-the-kill-switch-on-shadow), with `ithildin-paper`, `ithildin-runtime-paper` and `paper1` in place of shadow's names. Expect five things.
   1. One `cancel` of step 2's order, written before step 7's first restart. Only a halted instance ran then, so a halted instance sent it.
   2. A `cancelled` of that order. Paper answers a cancel first with a `cancel_answer`, whose reason says it is pending, and the `cancelled` follows within seconds.
   3. At least one `switch_done` after the `cancelled`. The first one's read prints `[0]`, so no order was left open.
   4. No `sending` entry.
   5. `ithildin status --account paper1` shows `execution/close` stored for the session's last decision. Where a merge replaced the VM, that can take until a few minutes after close+10.

#### Where no execution instance comes up

Nothing serves the kill switch, so a pull alone cancels nothing. Take step 7 at once, and restart the second instance without waiting for the first. Then read why they stayed down, with `sudo journalctl -u ithildin-execution@1` and `sudo journalctl -u ithildin-watchdog`, which names each container the watchdog killed. Record the run as failed.

Where neither instance has stored a new start 2 minutes after that, tell the owner, and pull the kill switch.

```bash
uv run --locked --extra ithildin ithildin switch pull --account paper1 --name restart-switch-down --reason "restart switch drill: no execution instance came up; ends once the owner has read why and its cancels are done"
```

The pull ends on exit code 4, because no instance serves it, and it keeps the next session from sending an order. The owner cancels the order close−20 sent on Alpaca's dashboard at once, without waiting for the pull to end, if Alpaca still takes the cancel. The owner clears the pull once two things hold: they have read why no instance came up, and the pull's cancels are done, as the second rule of [Every kill switch pull in these steps](#every-kill-switch-pull-in-these-steps) says.

```bash
uv run --locked --extra ithildin ithildin switch clear --account paper1 --name restart-switch-down --reason "<what the owner read>"
```

#### The order path's case

Start it by close−6, once both execution instances trade again, the forwarder runs and the kill switch is not pulled. Step 3 waits 3 minutes, and a pull after a failure should land before the close. Later than that, leave it for another session, and run the forwarder's case again there. Where it runs without execution's case, wait until close−20's decision has stored its send result, which the first command of execution's step 2 shows. A halt before that would stop the decision's order, and the comparison with paper's replay would read the decision as `differs`.

1. **Turn its switch off.** Expect the page of the forwarder's step 1, and `restart switches on but for alpha off`. Where the page does not come, turn the switch back on, kill nothing and record the run as failed.

   ```bash
   uv run --locked --extra ithildin ithildin restart off --account paper1 --component alpha --reason "restart switch drill, the order path's case"
   ```

2. **Kill both instances.**

   ```bash
   sudo docker kill --signal KILL ithildin-alpha-1 ithildin-alpha-2
   ```

3. **Expect the pages, the run's halt and the cap's record** within 3 minutes. `ithildin-alpha@1.service` and `ithildin-alpha@2.service` each page `failed and restarts` and then `failed and stays down`. Another is titled `ithildin paper: alpha reached its restart cap, and trading halts`. It can come twice, because both units fail at the same moment, and one of the two then says the run already held a halt. The listing shows `halt.json` and `caps/alpha.json`, and the record's last exit ends `status 8`.

   ```bash
   aws s3 ls --profile ithildin-paper --region us-east-1 --recursive s3://ithildin-runtime-paper/runs/paper/<YYYY-MM-DD>/ | grep -E 'halt\.json|caps/'
   aws s3 cp --profile ithildin-paper --region us-east-1 s3://ithildin-runtime-paper/runs/paper/<YYYY-MM-DD>/caps/alpha.json - | jq -r .last_exit
   ```

   Where a page or the listing says otherwise, go to [Where the order path's case fails](#where-the-order-paths-case-fails).
4. **Expect the tool to name the cap.** `uv run --locked --extra ithildin ithildin halt explain --account paper1` prints the run's halt and `alpha`'s restart cap.
5. **Turn the switch on and start both units,** whatever steps 3 and 4 showed. Expect `active` twice, and tell the owner where either is not. The run stays halted.

   ```bash
   uv run --locked --extra ithildin ithildin restart on --account paper1 --component alpha --reason "restart switch drill, the order path's case is done"
   ```

   ```bash
   sudo systemctl reset-failed ithildin-alpha@1 ithildin-alpha@2
   sudo systemctl start ithildin-alpha@1 ithildin-alpha@2
   sudo systemctl is-active ithildin-alpha@1 ithildin-alpha@2
   ```

About 30 minutes after the close the supervisor finds the run halted and ends on code 3, and the host pages that `ithildin-supervisor.service` failed and stays down. That page needs no action where it says status 3 and no alarm of the supervisor's came with it.

#### Where the order path's case fails

Pull `paper1`'s kill switch at once where nothing shows the run halted, which is any of these three.

1. A page says the run's halt could not be stored, that no run is named to halt, or that the restart cap could not be checked.
2. Step 3's listing reads the bucket and shows no `halt.json` 3 minutes after the kill.
3. Step 3's listing errors twice and the cap's page has not come.

```bash
uv run --locked --extra ithildin ithildin switch pull --account paper1 --name restart-switch-halt --reason "restart switch drill: nothing showed the run's halt stored; ends once the owner has read why and its cancels are done"
```

Before close−10 the pull waits up to two minutes and also cancels the order close−20 sent. From close−10 on it ends on exit code 4. On that code the owner cancels each order still open on Alpaca's dashboard, if Alpaca still takes the cancel, and the second rule of [Every kill switch pull in these steps](#every-kill-switch-pull-in-these-steps) says when to pull again.

Then take step 5 and record the run as failed, or leave it unrecorded where a merge replaced the VM. The owner clears the pull once two things hold: they have read why nothing showed the halt, and the pull's cancels are done, as that rule says.

```bash
uv run --locked --extra ithildin ithildin switch clear --account paper1 --name restart-switch-halt --reason "<what the owner read>"
```

#### Record the restart switch's drill and clear its hold

First check that the drill left nothing off, whether or not a case is recorded. Within 2 minutes of the last case, `ithildin status --account paper1` prints `restart switches all on (9)`, and `kill switch: not pulled` unless a case left its pull for the owner to clear. Where a switch is still off, turn it on again.

Then record each run once its cases are done, as [Record a drill](#record-a-drill) says. A row that one failed case belongs to is `failed`. The pages these cases expect belong to other rows' alarms, so neither record takes `--push`, and a page that never came makes the run `failed`. The note says which pages came and what was read, and names no boot id.

```bash
uv run --locked --extra ithildin ithildin drill record --account paper1 --drill restart-switch-crash --session <YYYY-MM-DD> --outcome held --note "<what the forwarder's and the order path's cases showed>"
uv run --locked --extra ithildin ithildin drill record --account paper1 --drill restart-switch-execution --session <YYYY-MM-DD> --outcome held --note "<what execution's case showed>"
```

The switches' pages show the first half of the row "A restart or scaling switch found off at a session's start, flipped or unreadable". Its second half, a denied read of the switches, is not drilled here, so neither record counts for that row.

After the order path's case, the next session's start holds every strategy, because the halted run stored no clean stop. That start pages soon after 09:00 New York time, under the row `The hold after a stop with no clean-shutdown record` in [Alarms on the order path](halts-and-drills.md#alarms-on-the-order-path), and the page is this drill's. Once that start has run, list the holds with `uv run --locked --extra ithildin ithildin halt explain --account paper1`, and clear each whose reason reads `<YYYY-MM-DD> ended uncleanly`, with the drill session's date, with [`ithildin halt clear`](#ithildin-halt-clear---account-a-haltid---reason-why). A clear tried before the outcome match has judged the session's orders is refused and changes nothing, so try again a few minutes later. Any other halt it lists has a cause of its own, so follow that halt's page. Until the clear, the strategies send no new order.

### Drill the log shipper's alarms on paper

The log shipper copies each platform unit's lines from the VM's journal to the environment's log store, and pages when that copy falls behind, when the journal fills too fast for it, or when journald drops lines. Its tests hold each alarm's line, and none shows that line leaving the VM. Every one of these alarms once carried a prefix that made the forwarder drop it, as [#759](https://github.com/l3a0/ithildin-runtime/issues/759) found, and no test saw it. So each drill below causes one alarm on paper's VM and passes only when its page reaches the owner's phone.

**Table:** The three drills, in the order to run them

| Short name | What the drill does | When, in New York time | The page's title |
| --- | --- | --- | --- |
| `shipper-suppressed` | Writes past journald's limit from one unit | Between 10:00 and 14:00, for about a minute | `ithildin paper: shipper.suppressed` |
| `shipper-load` | Writes past 1,000 lines a second from five units | Between 10:00 and 14:00, for four minutes | `ithildin paper: shipper.load` |
| `shipper-behind` | Refuses the shipper's writes to the store | From about 14:45 to about 09:00 the next morning | `ithildin paper: shipper.behind` |

#### Before the shipper's drills

1. **Take sessions in which no other drill stops paper's forwarder or replaces its VM.** The forwarder pages every one of these alarms, so a drill that stops it holds their pages back. All three can start on one day, and the last one ends the next morning.
2. **Run each while the forwarder runs**, from the 09:00 start to the 17:30 stop on a weekday that holds a session. An alarm written outside those hours pages at the next start.
3. **Start the first two just after a decision of paper's has stored its send result**, which `uv run --locked --extra ithildin ithildin status --account paper1` shows, so each ends before the next decision.
4. **Open a session on paper's VM**, as [Open a session on shadow's VM](#open-a-session-on-shadows-vm) says, with `--profile ithildin-paper` and the group `ithildin-paper-vm`. An agent can run every step, on the VM and on the laptop. The owner alone says whether each page reached the phone, and the record's `--push` follows that answer.
5. **Read the shipper's newest report**, and go on once it shows `lag 0%`. The shipper writes one every minute.

   ```bash
   sudo journalctl -u ithildin-shipper.service --since -5min -o cat | grep ': fill ' | tail -1
   ```

A second attempt must not repeat a cause whose alarm was written within the last hour. The forwarder holds a repeat back, for 15 minutes in the cause's first hour and for an hour after that, so a held page would read as a missing one. After an hour with no alarm of that cause, the next one pages at once as a new cause. Each drill says below what its second attempt does.

A merge may replace paper's VM at any time, and no drill asks anyone to hold one. The drill's units and its rule go with the old VM, so there is nothing to undo on the new one. Where the drill had already failed by then, record it as failed. Otherwise record nothing, and run it again from its first step, as [When a merge replaces the VM during a drill](#when-a-merge-replaces-the-vm-during-a-drill) says.

#### Drill the suppressed-lines alarm

journald limits how many lines one unit may write in 30 seconds, and drops the rest. The limit starts at 10,000 and [grows with the room the journal has left](https://github.com/systemd/systemd/blob/v255/src/journal/journald-rate-limit.c). It is 35,000 while 1 to 2 GiB is left of the journal's 2 GiB, and 37,500 at most. So the drill writes 60,000 lines at once.

journald says how many lines it dropped only when the same unit writes again after those 30 seconds, so the drill's unit waits 31 seconds and writes one more line. The unit's name starts `ithildin-`, because the shipper pages only for a unit it ships. The forwarder does not page this unit's own lines.

1. **Start the flood**, then run nothing else on the VM for a minute. journald can forget the count when another unit starts writing in the moment between the end of the 30 seconds and the unit's last line.

   ```bash
   sudo systemd-run --unit=ithildin-drill-flood.service bash -c 'seq 60000; sleep 31; echo the last line of the flood'
   ```

2. **Expect journald's line, then the shipper's alarm**, within 3 minutes of the start. The first reads `Suppressed <count> messages from ithildin-drill-flood.service`, with a count of about 25,000. The second starts `ALARM shipper` and names the cause `shipper.suppressed:ithildin-drill-flood.service`.

   ```bash
   sudo journalctl -u systemd-journald.service --since -10min -o cat | grep Suppressed
   sudo journalctl -u ithildin-shipper.service --since -10min -o cat | grep 'ALARM shipper'
   ```

3. **Expect the page on the phone** within 15 minutes of the `ALARM` line, titled `ithildin paper: shipper.suppressed`.
4. **Record it**, as [Record the shipper's drills](#record-the-shippers-drills) says. Where journald wrote no `Suppressed` line, the drill tested nothing, so record nothing and run it again.

A second attempt uses a new unit name, such as `ithildin-drill-flood-2.service`, because the alarm's cause names the unit. The drill can be rehearsed on shadow first, with shadow's profile and group, and only paper's record counts.

#### Drill the load alarm

The shipper pages once the journal takes 1,000 lines a second, counted over the minute between two of its reports. So the drill writes for four minutes, which covers at least two whole reports. It writes from five units at up to 250 lines a second each, about 1,200 a second in all. Each unit writes at most 7,500 lines in 30 seconds, under journald's lowest limit of 10,000, so this drill raises no suppressed-lines alarm. The units' names do not start `ithildin-`, which keeps their lines out of the log store.

1. **Wait until the page of the drill before it has come, or its 15 minutes have ended**, so each page reads as its own. Then start the five units, at least 5 minutes before paper's next decision.

   ```bash
   for n in 1 2 3 4 5; do sudo systemd-run --unit=drill-load-$n.service bash -c 'for s in {1..240}; do seq 250; sleep 1; done'; done
   ```

2. **Expect a report past 1,000 and the shipper's alarm** within 4 minutes. The report's `lines a second written to the journal` reads 1,000 or more, and the line after it starts `ALARM shipper` and names the cause `shipper.load`.

   ```bash
   sudo journalctl -u ithildin-shipper.service --since -10min -o cat | grep -E ': fill |ALARM shipper'
   ```

   Where the units have to stop early, run `sudo systemctl stop 'drill-load-*.service'`.

3. **Read the units' own lines 5 minutes after the start**, once the units have ended and before any wait for the page. The first line counts what they wrote in each minute. The units wrote fast enough where each minute between the first and the last, which are partial, holds 60,000 or more. The second line expects no suppressed line of these units, so it prints nothing.

   ```bash
   sudo journalctl -u 'drill-load-*' --since -6min -o short-iso | cut -c1-16 | sort | uniq -c
   sudo journalctl -u systemd-journald.service --since -10min -o cat | grep 'from drill-load'
   ```

   Where a minute between holds fewer and step 2 showed no alarm, the units wrote too slowly to test it, so record nothing and run the drill again.

4. **Expect the page on the phone** within 15 minutes of the `ALARM` line, titled `ithildin paper: shipper.load`.
5. **Record it**, as [Record the shipper's drills](#record-the-shippers-drills) says.

A second attempt waits an hour after the last `shipper.load` alarm in the shipper's lines, because every attempt shares that cause.

#### Drill the lag alarm

The shipper pages once its oldest unwritten line has waited 18 hours, which is 75% of its one-day bound. The drill gets there by refusing the shipper's writes overnight, with a firewall rule on the VM that rejects every packet from the shipper's own user. The lines stay in the journal, and the shipper writes them once the rule is gone.

The rule must be gone within 23 hours. CloudWatch Logs [refuses a batch of lines that spans more than 24 hours](https://docs.aws.amazon.com/AmazonCloudWatchLogs/latest/APIReference/API_PutLogEvents.html), and the shipper does not cut its batches by time, so a longer refusal can stop it for good, as [#824](https://github.com/l3a0/ithildin-runtime/issues/824) tracks. A timer on the VM therefore deletes the rule after 22 hours, whether or not anyone is there. It holds the clock time to fire at, because the 09:00 start can reload systemd, and [a reload starts a timer's count of hours again](https://github.com/systemd/systemd/blob/v255/src/core/timer.c).

**Table:** The lag drill's times, for a refusal started at 14:45

| When, in New York time | What happens |
| --- | --- |
| 14:45, Monday to Thursday, when the next day holds a session too | The rule goes in, and the shipper's writes fail |
| About 08:45 the next day | The lag reaches 75%, and the shipper writes its alarm |
| 09:00 | The forwarder starts and pages it |
| As soon as the page has come | A person deletes the rule |
| 12:45 | The timer deletes the rule, where it still stands |

A Friday does not work, because the alarm would wait for Monday's start. Start between 14:30 and 15:00. An earlier start leaves less time between the 09:00 page and the timer.

The rule goes on the VM rather than on the shipper's role in AWS. Paper's bootstrap allows that role one inline policy, so the drift check would page a second one, an apply would remove it, and it would outlast a replaced VM.

While the rule stands, `ithildin alarm explain` cannot read any alarm reason paper has written since the refusal began. Read those on the VM the same day, as [Where an alarm's reason is read](#where-an-alarms-reason-is-read) says, because a merge that replaces the VM takes them with it.

1. **Note the VM's instance id and the shipper's last count.** The id is the one the session was opened with. The count is the number before `removed by rotation unshipped` in the report that [Before the shipper's drills](#before-the-shippers-drills) reads.
2. **Start the timer, then insert the rule**, and list the chain. Expect `Running timer as unit: drill-shipper-behind.timer`, and a line holding `--uid-owner 60110 -j REJECT`, which is the shipper's user.

   ```bash
   sudo systemd-run --on-calendar="$(date -u -d '+22 hours' '+%F %T UTC')" --unit drill-shipper-behind /usr/sbin/iptables -w 30 -D OUTPUT -m owner --uid-owner ithildin-shipper -j REJECT && { sudo iptables -w 30 -C OUTPUT -m owner --uid-owner ithildin-shipper -j REJECT 2>/dev/null || sudo iptables -w 30 -I OUTPUT 1 -m owner --uid-owner ithildin-shipper -j REJECT; }
   sudo iptables -S OUTPUT
   ```

   Where `systemd-run` says the unit is already loaded, an earlier run on this boot left it, and this line inserted no rule. Any rule in the list is then an old one, whose timer has gone or ends too early for this run. Clear both, wait for a report that shows `lag 0%`, and run this step again. Any of the three may say there is nothing to clear.

   ```bash
   sudo iptables -w 30 -D OUTPUT -m owner --uid-owner ithildin-shipper -j REJECT
   sudo systemctl stop drill-shipper-behind.timer
   sudo systemctl reset-failed drill-shipper-behind.service drill-shipper-behind.timer
   ```

   The list also shows the firewall step's own rule, a line holding `-d 169.254.169.254/32 -m owner ! --uid-owner 0 -j REJECT`. It keeps the instance metadata service, which hands out the VM role's credential, to root. No command of this drill removes it. Where it is missing, put it back at once and tell the owner.

   ```bash
   sudo iptables -w 30 -I OUTPUT 1 -d 169.254.169.254/32 -m owner ! --uid-owner 0 -j REJECT
   ```

3. **Expect the refusal within 2 minutes.** The shipper's lines read `no line written to the log store: logs did not answer after 3 tries, the last with 0`, about every 25 seconds.

   ```bash
   sudo journalctl -u ithildin-shipper.service --since -3min -o cat | grep 'no line written'
   ```

   Where none comes, delete the rule as step 6 says, record nothing, and find out why the rule did not hold.

4. **The next morning, check the same VM still holds the rule.** Read the group's instance id as [Open a session on shadow's VM](#open-a-session-on-shadows-vm) says, with paper's names, and expect the id from step 1. Then, on the VM, expect `sudo iptables -S OUTPUT` to list the rule. Another id means a merge or a replacement ended the attempt, and the lines the old VM held since the refusal began never reach the log store. A reboot of the same VM drops the rule too, and loses none. In both cases record nothing, and run the drill again on another day.
5. **Expect the page on the phone soon after 09:00**, titled `ithildin paper: shipper.behind`. The alarm repeats each minute, so a second page can come with it or follow it. On the VM, the alarm's first line is from about 18 hours after the refusal began, and its reason names the store's last refusal.

   ```bash
   sudo journalctl -u ithildin-shipper.service --since -6h | grep 'ALARM shipper' | head -1
   ```

6. **Delete the rule as soon as the page has come**, then stop the timer and list the chain. Where no page has come by 12:30, delete it all the same. Expect no line holding `60110`, and the firewall step's own rule on `169.254.169.254/32` still there, which step 2 says how to put back. Where the delete says the rule does not exist, the timer already deleted it.

   ```bash
   sudo iptables -w 30 -D OUTPUT -m owner --uid-owner ithildin-shipper -j REJECT
   sudo systemctl stop drill-shipper-behind.timer
   sudo iptables -S OUTPUT
   ```

7. **Expect the shipper to catch up within 10 minutes.** The newest report shows `lag 0%`, and its count of lines `removed by rotation unshipped` is no higher than step 1's, so no line was lost.

   ```bash
   sudo journalctl -u ithildin-shipper.service --since -5min -o cat | grep ': fill ' | tail -1
   ```

   Where the lag does not fall, the shipper's lines say why. Tell the owner at once, because the journal holds the unwritten lines for 7 days at most, and a merge that replaces the VM loses them sooner.

8. **Record it against the session in which the page came or was due**, as [Record the shipper's drills](#record-the-shippers-drills) says.

A second attempt runs on another day.

#### Record the shipper's drills

Run one line per drill from a checkout of `main` on the laptop, as [Record a drill](#record-a-drill) says, once its page has come or its wait has ended. Before the first record on paper, read back that paper's bucket refuses a rewrite of a record, as [Drill shadow before paper's gate](#drill-shadow-before-papers-gate) says.

```bash
uv run --locked --extra ithildin ithildin drill record --account paper1 --drill shipper-suppressed --session <YYYY-MM-DD> --outcome held --push arrived --note "<the count journald suppressed, and when the page came>"
```

```bash
uv run --locked --extra ithildin ithildin drill record --account paper1 --drill shipper-load --session <YYYY-MM-DD> --outcome held --push arrived --note "<the rate the alarm gave, and when the page came>"
```

```bash
uv run --locked --extra ithildin ithildin drill record --account paper1 --drill shipper-behind --session <the date the page came or was due> --outcome held --push arrived --note "<when the refusal began and ended, when the page came, and the lag after it>"
```

Record `--outcome held` only where every expectation of the drill's steps held, and `--outcome failed` otherwise. Record `--push missing` where the owner says no page came within 15 minutes of the shipper's `ALARM` line, or for the lag drill by 12:30. Record it too where that line never came, though the drill caused what it reports. The note then says whether the drill's own read showed the line, which tells a page lost on its way to the phone from an alarm the shipper never wrote. The lag drill's `--session` is the date of the morning its page came or was due. Where the page is missing, tell the owner at once, because a real alarm of the shipper's would be missing too. Each record goes on [#762](https://github.com/l3a0/ithildin-runtime/issues/762) as a dated comment without its `by`, and the last passing one closes that issue by hand.

### Send paper's first order

Paper's first orders measure what Alpaca does with an order the platform sends, cancels and closes, as [#513](https://github.com/l3a0/ithildin-runtime/issues/513) lists. Two runs send them, in this order.

1. **The drill strategy's order comes first.** Paper's own decision sends it once the owner switches `drill_rest` on, as [Send the first order with the drill strategy](#send-the-first-order-with-the-drill-strategy) says. It measures what Alpaca does with a strategy's order from the decision to the next decision's recover, and sends no cancel.
2. **The contract-suite command follows, on a later day with `drill_rest` off.** It sends, cancels and times its own order, which the measurements of a cancel need.

The command runs inside execution's container on paper's VM, because only that container's user can read the broker key. It sends each order through `OrderPath`, so the risk gate checks it, the journal holds it before it is sent, and the account's lease covers each send and cancel. Its orders belong to no strategy, so they stay out of every strategy's book, and reconciliation still counts them.

The command runs inside paper's session, on a day every paper strategy is off. It refuses to start on any account but paper's, while any paper strategy is on, while an earlier run has no record of its end, where a person's confirmed fill landed or a fill came in dispute after the decision it takes read the broker, before the open, and once close−16 has passed. After the refusal on a confirmed fill, or on a fill in dispute once the dispute has ended as [End a fill in dispute](#end-a-fill-in-dispute) says, run it again in the next session, because close−20's decision is the only one a run can take. It reads each strategy's switch again just before its order goes out.

#### Send the first order with the drill strategy

`drill_rest` decides every 20 minutes, from 10:00 to close−20 New York time. It holds one share of GLD after a session's first decision and after every second decision after it, and none after the decisions between, as `src/ithildinruntime/strategies/drill_rest.toml` says, so a full session ends flat. Paper's setup switched it off before the broker key was written. Once it is on, each decision moves the account to that decision's target through `OrderPath`, so the strategy sends one order of one share at every decision, a buy and then a sale. A decision before close−20 sends a market order for the day, and the decision at close−20 a market-on-close order, which on a full day Alpaca's paper account keeps working until just before the close, as [How each mode fills a market-on-close order](architecture/09-decisions.md#how-each-mode-fills-a-market-on-close-order) says. The first order passes data, the alpha model, sizing, the risk gate, the journal and Alpaca's adapter, as any strategy's order does, and the fill time step 6 records shows when Alpaca filled it.

Alpaca's two rules on trading within one day do not stop the drill. The $25,000 minimum of the pattern day trader rule is gone, as Alpaca's [Intraday Margin Rule](https://docs.alpaca.markets/us/docs/the-intraday-margin-rule) page says, and a paper account starts with 100,000 dollars. Alpaca's [wash trade rule](https://docs.alpaca.markets/docs/user-protection), which applies to paper, rejects an order that could meet an open order of the account on the other side. The drill never sends one, because a decision that finds the strategy's own open order in GLD and needs another quantity halts before it plans (`execution/orders.py`'s `plan_orders`), and the adapter reads Alpaca's refusal as `rejected` all the same.

1. **Wait for every item under [#513](https://github.com/l3a0/ithildin-runtime/issues/513)'s "Waits on"** that still holds the order, since while no registered sample is open on paper no drill on the paper gate's list holds it, as [How a drill counts toward a gate](halts-and-drills.md#how-a-drill-counts-toward-a-gate) says, and for step 7 of [Give paper its broker key and open its account](#give-paper-its-broker-key-and-open-its-account) to show a recover with no halt.
2. **Pick a session.** While the account holds none of the share, the decisions at 10:00, 10:40, 11:20 and so on, every 40 minutes, each buy one, and the decisions between send nothing. So the first decision of that kind after the switch sends the first order, within 40 minutes of it.
3. **Check the session's release, then switch the strategy on**, after that day's 09:00 New York start and before 15:20 New York time on a full day, or 12:40 on a half day, the last decision that buys. Read `ithildin status --account paper1`, and take the digest from its line that starts `run <YYYY-MM-DD>` with the session's New York date and ends `Its supervisor's starts used <digest>`, because status also prints yesterday's run. Switch the strategy on only where the line names exactly one digest, and otherwise leave it off and pick a later session. No drill record holds the switch while no registered sample is open on paper, as [How a drill counts toward a gate](halts-and-drills.md#how-a-drill-counts-toward-a-gate) says. Switch it on, and check that status no longer shows it off.

   ```bash
   uv run --locked --extra ithildin ithildin strategy on --account paper1 --strategy drill_rest --reason "paper's first order"
   ```

4. **Read the order** after the first decision that buys. Status names the decision on the session's line `run <YYYY-MM-DD> stage execution/send: decision <decision>`, as a UTC time `YYYYMMDDTHHMMSSZ`. The first lines printed name each strategy, how its send ended and why, and the rest name each order and its state.

   ```bash
   aws s3 cp --profile ithildin-paper --region us-east-1 s3://ithildin-runtime-paper/runs/paper/<YYYY-MM-DD>/<decision>/execution/send/outcome.json - | jq -r '(.body.entries[0].strategies[] | .strategy + " " + .end + " " + .reason), (.body.entries[0].orders[] | .client_order_id + " " + .state)'
   ```

   Expect `ith-drill_rest-<decision>-01 Acknowledged`, and Alpaca's paper dashboard shows the order. Where `aws` says to reauthenticate using `aws login`, sign in with `aws login --profile ithildin-owner` and read again. Any other reading, no send line for the session, or any other error from `aws`, means stop, and none of them proves that nothing was sent. Switch `drill_rest` off, read why from that read, or with the command status prints on a line that halted, look the order up on Alpaca's dashboard, and record what both show on [#513](https://github.com/l3a0/ithildin-runtime/issues/513).
5. **Read the next decision's recover** with `ithildin status --account paper1` after that decision, 20 minutes after the order's, because recover runs at each decision. No halt means the journal's share of GLD and Alpaca's agree. Any halt means stop: switch `drill_rest` off, read the halt with the command status prints on its line, and raise it on [#513](https://github.com/l3a0/ithildin-runtime/issues/513) before any clear.
6. **Record the run on [#513](https://github.com/l3a0/ithildin-runtime/issues/513)**: the order's id, its state, the time Alpaca shows it filled against the decision's time, and the status of the decision after it.

While the strategy is on, paper sends an order at every decision, 18 on a full day. Before the contract-suite command runs, switch `drill_rest` off once the account holds none of its share: after the close of a full day, once Alpaca's dashboard shows the sale of close−20 filled and no GLD held, and before the next session's first decision, with `ithildin strategy off` as step 1 of [Run a step](#run-a-step) says. A switch-off while the drill holds its share leaves that share held, and Alpaca's GLD then counts it beside a run's. So start no `buy` while Alpaca's dashboard shows any GLD held.

#### What the command does

**Table:** The four steps of `python -m ithildinruntime.runtime.suite`

| Step | When | What it does |
| --- | --- | --- |
| `buy` | Started after the decision at close−40 and before close−20 | Waits for the session's first decision made after it starts, the one at close−20, then sends a market-on-close order for one share of GLD at once, before close−16. It looks the order up until Alpaca lists it, cancels it at close−13, looks it up until the cancel settles, and times a full order list five times. Where a step fails after the send, it cancels the order at once |
| `sell` | A later session, started after the decision at close−40 and before close−20 | Sends a market-on-close sale of every share an earlier run's fill left, the same way, and never cancels it |
| `pages` | After the session's read after the close | Reads the account's orders and activities in pages of one row, and once whole, and compares the rows. `--page <n>` sets another size. A read that holds an id twice is a difference, and so are rows a read cut short kept that are not the first rows of the other read. Otherwise a read cut short leaves its list unmeasured, and the list's line names the `--page` to rerun with where one can measure it |
| `release <run> <reason>` | Once a run's records show it ended with no record of its end, while execution's container runs, as [Release a run that ended without its end](#release-a-run-that-ended-without-its-end) says | Looks up each order the run left unsettled, sends nothing, and journals the run's end once, however often it runs |

Each order is held to the hard caps alone, under the stress record of the paper strategy that trades GLD, because a run has no strategy file of its own. The gate reads the quote and V from the decision a step waits for, and judges the quote's age when the order goes out. So a step waits for a decision made after it starts, rather than taking an earlier decision whose quote could be 20 minutes old.

#### Run a step

1. **Switch every paper strategy off** before the session's first decision. First read `ithildin status` for a close after a broker's own trade that is not done, and wait for it, because a switch-off ends it. Then run the switch-off from a checkout at or after [PR #544](https://github.com/l3a0/ithildin-runtime/pull/544), because an older `ithildin` halts on a journal that holds a run, with `uv run --locked --extra ithildin ithildin strategy off --account paper1 --strategy <strategy> --reason "the contract suite's run"` for each, and check with `uv run --locked --extra ithildin ithildin status --account paper1`. Leave them off until the account holds no suite position.
2. **Open a session on paper's VM**, as [Open a session on shadow's VM](#open-a-session-on-shadows-vm) says, with `--profile ithildin-paper` and the group `ithildin-paper-vm` in place of shadow's. Check that paper runs a release that holds the command, because a step started with `-d` on an older one fails with no line at all. `sudo docker exec ithildin-execution-1 python -m ithildinruntime.runtime.suite --help` prints a usage line naming `buy`, `sell`, `pages` and `release`. A line ending `No module named ithildinruntime.runtime.suite` means paper's release predates [PR #544](https://github.com/l3a0/ithildin-runtime/pull/544), so wait for a promotion to bring it, as [Run the promotion job now](#run-the-promotion-job-now) says.
3. **Start the step detached**, so a Session Manager session that drops after 20 idle minutes does not stop it. Start `buy` or `sell` after the decision at close−40 and before close−20, the session's last decision, so the decision it waits for is close−20's. On a full day the close is 16:00 New York time, so start it between 15:20 and 15:40. On a half day the close is 13:00, so start it between 12:20 and 12:40. The step refuses a start at or before close−40 and exits 2, because a step started earlier would take an earlier decision, and a `buy`'s order would then rest for hours before its cancel at close−13.

   ```bash
   sudo docker exec -d ithildin-execution-1 python -m ithildinruntime.runtime.suite buy
   ```

   Run `pages` and `release` without `-d`, since each takes seconds and prints its lines. A merge needs no holding back while a step runs. A step whose container stops, as when paper's VM is replaced, ends with no `end` record, so release it on the VM now in service, as [Release a run that ended without its end](#release-a-run-that-ended-without-its-end) says, and start the step again in a session whose time has not passed.

   ```bash
   sudo docker exec ithildin-execution-1 python -m ithildinruntime.runtime.suite pages
   ```

4. **Read each step's record** from the laptop once the step has had time to finish, about 15 minutes after close−20 for `buy`. A detached step prints nothing the session can see, so its records are what it found. Each run keeps them under the session's run, in a folder named for the run's UTC start, as `NN-step.json`, numbered in the order the steps ran.

   ```bash
   aws s3 ls --profile ithildin-paper --region us-east-1 --recursive s3://ithildin-runtime-paper/runs/paper/<YYYY-MM-DD>/ | grep /execution/suite/
   ```

   ```bash
   aws s3 cp --profile ithildin-paper --region us-east-1 s3://ithildin-runtime-paper/<key> - | jq .
   ```

   The `start` record names the run's journal entry number, which `release` takes. The last record is `end` where the run reached its end. Its `code` is the step's exit code, so read it rather than the wording, and its `said` names each step that failed and what is left where the run ended with an order unsettled.

   Three cases call for more than reading.

   1. **No record of the step by close−5.** The step died before it stored a record, and a detached step's output reaches no log. Start it again in a later session. Where that refuses with code 2, naming a run with no end, release that run first.
   2. **A `start` record that says the run was not journaled.** Nothing was sent. Release a run only where a later start refuses with code 2 and names it, since the entry can land while its answer is lost.
   3. **An order the run left unsettled.** Its records say so: the `end` record names an order that "is unsettled", or says the run's end was not journaled, or the last record of a run whose `start` names it is not `end`. The supervisor halts paper's whole session at close−10 on an order in doubt, as [Alarms on the order path](halts-and-drills.md#alarms-on-the-order-path) says. Run `release` as [Release a run that ended without its end](#release-a-run-that-ended-without-its-end) says, and `sell` once a share is held. Where paper's session halted, the next session's start places a hold on every strategy, and execution's start in the next trading session looks the order up. Read status and clear the hold as the paragraph below says for a cancel, which holds for an order in doubt the same way, before step 6. Where the start gave the order up as `Lost`, it paged, and that page's step comes before the clear.

   A `settled` record that says a cancel "did not settle by" its deadline belongs to a run that has its end, so `release` changes nothing. The order stays `CancelSent`, and the supervisor halts paper's session at close−11. Execution's start in the next trading session looks the cancel up. Read `ithildin status --account paper1` at or after 09:20 New York time, which status prints as 14:20Z in winter and 13:20Z in summer, or 20 minutes after a later boot of the VM. The supervisor's 15 minutes count from its first start a little after the 09:00 start timer, and it judges the cancel before each beat, so the 5 minutes more leave room for both.

   1. **Status shows a halt of that session's run.** The supervisor stopped there and writes no more heartbeats. Where its reason names the order or cancel the earlier session left, execution's start already looked it up and left it unsettled, so the owner rules on the account, apart from on a weekday market holiday, as below. Otherwise follow the reason.
   2. **Status shows no halt, and a heartbeat stamped at or after 09:20.** Clear the hold with [`ithildin halt clear`](#ithildin-halt-clear---account-a-haltid---reason-why) before step 6. Where the supervisor halts that session after the clear, follow that halt's page the same way.

   A weekday market holiday's run is the exception. Its plan holds no decision, so its start looks nothing up, yet the supervisor still halts it on the cancel once the 15 minutes pass. That halt does not mean a lookup failed, so read status again in the next trading session, as this paragraph says, once its start has looked the cancel up.

5. **Sell what a fill left.** After every `buy` whose order did not end `Cancelled`, run `sell` in a later session, the same way, before any strategy is switched on. No `ithildin` command shows a run's share. Alpaca's paper dashboard shows the account's GLD, and `sell` itself refuses with code 2, naming no share to sell, where no run holds one.
6. **Switch the strategies back on** once the account holds no share a run bought. Check that a session after the sale has run its recover with no halt, which `ithildin status --account paper1` shows, since recover halts where the journal's GLD, a run's share included, differs from Alpaca's. Then switch each back on with `uv run --locked --extra ithildin ithildin strategy on --account paper1 --strategy <strategy> --reason "the contract suite's run is done"` for each.

#### What each exit code means

A step run without `-d` ends with one of three codes, which its last line explains. A detached step's last record says the same.

**Table:** The exit codes of a contract-suite step

| Code | Meaning | What to do |
| --- | --- | --- |
| 0 | Every step held | Read the records |
| 1 | A step failed once the run had started, such as an order Alpaca never listed, a cancel that Alpaca refused or that did not settle, a record that could not be stored, a step that raised, or a run's end that was not journaled | Read the records. Where the run left an order unsettled, as step 4's third case lists, run `release` as [Release a run that ended without its end](#release-a-run-that-ended-without-its-end) says |
| 2 | The run could not start, and journaled nothing, such as on another account, with a strategy on, before the open or past close−16 | Fix what the line names, and start again in a later session where its time has passed |

`pages` ending 1 never calls for a release, since it journals nothing. Its comparison measures a list where both its reads are whole and either read holds more rows than one page, or where the reads show an id held twice or a cut read whose rows are not the first rows of the other read. A line that adds that its record was not stored ends the step with code 1 too, so run `pages` again. The line for each list says one of five things.

1. **`the same`.** The two reads agree, and the list held. Where the line adds that one page reads the rows, which measures nothing, the list is unmeasured instead, so run `pages` again with a `--page` smaller than the number of rows the whole read gives, and at most 100. A list of one row or none is measured by no page, and nothing is owed.
2. **`not the same`.** The two whole reads differ, a read holds an id twice, or the rows a read cut short kept are not the first rows of the other read. Record the line on [#513](https://github.com/l3a0/ithildin-runtime/issues/513), with the line of any later run for the same list beside it. Where the line names an id held twice, only a broken paging rule makes that. A row booked between the two reads can make any other difference.
3. **`unmeasured`, naming a `--page`.** The read in pages was cut short by the call's 20-second deadline, its size limit or the run's own request budget, and the rows it kept match the whole read's first rows. Run `pages` again with the `--page` the line names, of at most 100. Where the line adds that the rerun may be cut short again, no page that measures the list reads it in fewer requests, so record the line on [#513](https://github.com/l3a0/ithildin-runtime/issues/513) if the rerun is cut short too. One `--page` sets both lists' page, so a list can need a run of its own, and that run can end with code 1 from the other list's line. Read each list's result from the run that named its page.
4. **`unmeasured`, naming no page.** Either the whole read was cut short, so how many rows the list holds is unknown, and the line goes on [#513](https://github.com/l3a0/ithildin-runtime/issues/513). Or the list holds one row or none, which no page measures, and nothing is owed.
5. **`a read failed`, naming the error.** A read raised. Record the line on [#513](https://github.com/l3a0/ithildin-runtime/issues/513), and run `pages` again a minute later. Where the line names `RateLimited`, the two reads made more requests than Alpaca allows in a minute, and a larger `--page`, of at most 100, makes fewer.

Run it between about close+5 and close+30. Once a clean session's stop is stored, execution's container is gone most of the time until 17:30, and the command prints Docker's own line, such as `No such container`, and exits 1, which is Docker's and not the step's code 1.

#### Release a run that ended without its end

A run that died, that raised, or that ended with an order unsettled leaves no record of its end, and the next run refuses to start until it has one. No session's recover settles a run's order, because recover settles only the orders of a decision's plan. Release the run with the entry number from its `start` record and a reason, as soon as its records show it needs one. Execution's container runs until 17:30 in a session the supervisor halted, and until about close+30 in one that ended clean. Outside that, the command prints Docker's own line, such as `No such container`, and exits 1, which is Docker's and not the step's code 1. Where the container has stopped, release the run in the next session, in the same hours. Where `release` answers that the run has a record of its end already, the journal holds the run's end, so `release` has nothing left to do.

```bash
sudo docker exec ithildin-execution-1 python -m ithildinruntime.runtime.suite release <run> "<what the journal showed>"
```

Release looks each order still unsettled up at Alpaca first, sends nothing, and journals what it finds. Where one stays unsettled, it journals no end and ends with 1. An order Alpaca never received is given up only after the close, so run `release` again then. A line that says an order `is Lost` means the platform gave it up, and an `ALARM` line that says it may be lost means it may have. No page follows either. Look at Alpaca's site for an order or a fill the platform does not count, and where it shows one, tell the owner.

#### Rolling paper back after a run

A release from before the contract-suite run halts every fold of a journal that holds a `suite` or `suite_end` entry, because it cannot read either kind. So once a run is journaled, roll paper back only to a release that contains this command, as [Rule 6: a rollback is a pin to an earlier digest](architecture/07-deployment.md#rule-6-a-rollback-is-a-pin-to-an-earlier-digest) says.

### Open a registered sample on paper

A strategy's paper run counts only from its sample's opening, so an opening that slips costs days and one made in error costs the registration. The registration is a file the owner merges, [A strategy is judged over a sample](design.md#a-strategy-is-judged-over-a-sample-and-runs-unchanged-through-it) says what it holds, and the command below checks everything a repository, a bucket and a journal can show.

These steps are for a strategy this repository holds. They put its registration, the comments that registration links and its end file in public, so take none of them for a private strategy, and ask the owner instead. [Keep a private strategy's sample out of public pages](#keep-a-private-strategys-sample-out-of-public-pages) gives the rules.

#### Before the first opening

Two things no command checks. Each is done once, and its result goes as a dated line on the issue that opens the sample, [#917](https://github.com/l3a0/ithildin-runtime/issues/917) for the first.

1. **See the page for an unreadable sample's record reach the phone.** It goes through a CloudWatch alarm rather than through either route the command checks. In a week with no failed promotion, set the alarm by hand and expect one push and one email on paper's own channels, whose words say a read failed. The alarm returns to `OK` by itself. No run failed, so nothing else follows.

   ```bash
   aws cloudwatch set-alarm-state --profile ithildin-paper --region us-east-1 --alarm-name ithildin-paper-promotion-read-failed --state-value ALARM --state-reason "drill: the page for a read that failed"
   ```

2. **Read the first whole comparison of a paper session with its replay**, as the third proof after the table under [Alarms on strategy samples](halts-and-drills.md#alarms-on-strategy-samples) asks. It is `runs/paper/<YYYY-MM-DD>/<close−20 decision>/monitoring/replay/replay.json` of the first session that sent an order and compared every decision. That was the session of 2026-12-28, and [all 18 of its decisions matched](https://github.com/l3a0/ithildin-runtime/issues/908#issuecomment-8164440642), so only its dated line is left.

#### Open it

1. **Check the comments the registration links**, before the merge. Each has to be on [#46](https://github.com/l3a0/ithildin-runtime/issues/46), written by the owner for this strategy and sample, dated before the day the sample opens, and not edited since. The command reads that a link is there and not what it says.
2. **Switch the strategy off once it is flat.** A sample opens from flat, and a strategy left on can enter a position on any day before the opening. A switch-off closes no position, so wait until Alpaca's site shows no position and no open order in its instruments. `ithildin status` prints neither, apart from what a close after a broker's own trade has left. Where another strategy trades the same instrument, the site cannot tell the two apart. Step 4's check can, once the registration is on `main`, so its date must then leave time for this one to become flat. Then run:

   ```bash
   uv run --locked --extra ithildin ithildin strategy off --account paper1 --strategy <strategy> --reason "a registered sample opens from flat"
   ```

3. **Merge the registration** as the owner, on a day that leaves a night for the promotion job before the session it names. The session is the next one after the night paper takes the release holding it.
4. **Check it on any day** before then, from a checkout of the commit the command names, signed in as [How to run the tool](#how-to-run-the-tool) says. The command reads shadow's bucket too, so both profiles must answer.

   ```bash
   uv run --locked --extra ithildin ithildin sample open --registration <name> --check
   ```

   Each `refuses:` line names what is left. The one on the strategy's switch stands until the next step. A line that a route changed names the drills that show it, and one passing run on shadow is enough.
5. **Switch the strategy on and open it** after the session before has closed and before 09:00 New York time on the day it names, when the host's timer starts that session's run. The promotion job gives paper a new release between 23:00 and 12:45 UTC. An opening made before that night's promotion was checked against the release it replaces, so open after it where the morning allows:

   ```bash
   uv run --locked --extra ithildin ithildin strategy on --account paper1 --strategy <strategy> --reason "its sample opens now"
   ```

   ```bash
   uv run --locked --extra ithildin ithildin sample open --registration <name>
   ```

   Expect a last line naming the journal entry that opens the sample and the first session it counts.
6. **Where it stopped partway**, run the same command again before 09:00. It finishes the opening or says it is done. If it will not open by then, go to the next section, which starts with the strategy's switch.
7. **Save what each cost was read from**, on the same day. Save the page behind each source the registration names, for a term counted or left out, with its date and outside the repository, because the vendor's page can change. The same pages are saved again when the sample ends.

A route that changes during the sample asks for no drill, so its next page is the first to show it.

#### When the session was missed

An opening is journaled before 09:00 New York time on the day it names, or never.

1. **If the strategy is on and flat, switch it off**, before that session's first decision where that is still possible, unless step 4's command above prints `nothing to do: entry <n> opened the sample` and names no entry that ended it. One left on can enter a position, and the next opening then waits until it is flat. Leave on a strategy that holds a position or has a working order until it has neither, because a switch-off closes no position. One already off stays as it is, because a second switch-off ends a close after a broker's own trade.
2. **Once that session has closed, run the withdrawal.** It reads the journal, closes an opening that was begun and never journaled, and says so where there is none to close:

   ```bash
   uv run --locked --extra ithildin ithildin sample withdraw --registration <name> --reason "<why>"
   ```

3. **Do what its last line calls for.**
   - `withdrew the opening`, `was withdrawn` or `no opening of <name> was begun`: the sample never opened. The owner merges a new registration naming a later session, and an end file for the old one whose cause is `never_opened`.
   - `ended another way`: the sample ended, so the next one needs a new registration. A strategy that is off stays off. One that is on is switched off once it holds no position and has no working order, and until then it trades on with its numbers exploratory, unless its sample ended because it was retired, whose halt lets it send no new order. Nothing but a close after a broker's own trade then closes a position it kept, until [#738](https://github.com/l3a0/ithildin-runtime/issues/738). Where step 4's check names no entry that ended it, tell the owner.
   - `entry <n> opened the sample`: the sample opened, and paper then did not trade that session. Switch the strategy on again if a step here switched it off, unless step 4's check names an entry that ended the sample, in which case do what `ended another way` says. Where the line says `opened.json` is not stored, that record is lost, so tell the owner first. What stopped the session decides how it counts, as the table on what pauses a sample says in [A strategy is judged over a sample](design.md#a-strategy-is-judged-over-a-sample-and-runs-unchanged-through-it).
   - Any other line: merge nothing until what it says is settled, and run it again.

### Read the broker's clock offsets on paper

Each new order on paper first reads Alpaca's clock and records how far it was from the platform's, as [The broker's clock before each new order](architecture/06-runtime.md#the-brokers-clock-before-each-new-order) says. The tolerance is 2 seconds, and nothing yet has measured how close paper's offsets come to it. So before the step that leaves paper, read every offset paper recorded and post the largest and the spread on [#658](https://github.com/l3a0/ithildin-runtime/issues/658), or give them to the owner where step 3 says so. A largest offset past 1 second, half the tolerance, goes to the owner as a change to a limit.

1. **Copy paper's reads** into an empty folder, in a tab holding paper's keys, as [Reach the paper account](#reach-the-paper-account) says. Each read is one file named `clock-<order>-<n>.json` under its decision's send stage.

   ```bash
   aws s3 cp --profile ithildin-paper --region us-east-1 --recursive s3://ithildin-runtime-paper/runs/paper/ clock-reads/ --exclude '*' --include '*/execution/send/clock-*.json' --include '*/execution/suite/clock-*.json'
   ```

2. **Print the count, the largest offset by size and the spread**, in microseconds. A send stage's file holds its read inside `body`, and the contract suite's holds it bare, so the filter reads both. A positive offset means Alpaca's clock was ahead. A count of 0 means paper has sent no order yet, so there is nothing to post.

   ```bash
   find clock-reads -name 'clock-*.json' -exec cat {} + | jq -s '[.[] | .body.entries[0].offset_us // .offset_us] | if length == 0 then {reads: 0} else {reads: length, largest: (map(if . < 0 then -. else . end) | max), lowest: min, highest: max, spread: (max - min)} end'
   ```

3. **Post the five figures on [#658](https://github.com/l3a0/ithildin-runtime/issues/658)**, with the first and last session they cover. Where a private strategy sent an order in any of them, give the owner the figures and the sessions instead, and post nothing, as [Keep a private strategy's sample out of public pages](#keep-a-private-strategys-sample-out-of-public-pages) says. Where `largest` is past 1000000, say so beside the figures, so the owner rules on the tolerance before paper is left.

### Publish the runtime's image

Each push to `main` publishes the runtime's image, through `.github/workflows/publish.yml`, as [Which jobs build and publish the image](architecture/07-deployment.md#which-jobs-build-and-publish-the-image) says. Three steps are the owner's, two once at the start and one whenever a run fails.

#### Move the test role's trust, when the publishing workflow merges

The test role trusts one workflow file on `main`. The pull request that adds `publish.yml` moves that trust from `ci.yml` to `publish.yml` in `infra/test/bootstrap/roles.tf`, and no workflow applies the bootstrap.

1. Merge the pull request. Its first `Publish` run fails at its `aws` job's `configure-aws-credentials` step, with AWS refusing to assume the role, so nothing publishes yet. Applying before the merge instead would fail every `aws` run of a merge that lands in between.
2. In a checkout of `main`, run step 5's `init` and `apply` from [Set it up, before the merge that adds it](#set-it-up-before-the-merge-that-adds-it) again, with the test account's keys exported as [Reach the test account](#reach-the-test-account) says, and end them by its last step when done.
3. Read the trust back with `aws iam get-role --role-name ithildin-test-ci --query 'Role.AssumeRolePolicyDocument.Statement[0].Condition'`, with those keys, and expect its `sub` to end in `workflows/publish.yml@refs/heads/main`.
4. Re-run the failed `aws` job of every `Publish` run that failed between the merge and the apply, from each run's page, with "Re-run failed jobs". Each reuses the image its run built, which the run keeps 7 days.
5. Record the apply as a dated line on [#319](https://github.com/l3a0/ithildin-runtime/issues/319).

Reverting the publishing workflow needs the same apply from `main` after the revert merges, as [Roll back a bad apply](#roll-back-a-bad-apply) says of the bootstrap.

#### Make the image's package public, after its first publish

The VM pulls the image by digest with no GitHub credential, which works only once the package is public. GitHub makes a new package private.

1. Wait for the first `Publish` run whose `publish` job passed. Its summary names the digest it pushed.
2. Open the package's settings, at `https://github.com/users/l3a0/packages/container/ithildin-runtime/settings`, and under "Danger Zone" change its visibility to public.
3. Check it with no login and no Docker. Ask for an anonymous token with `t=$(curl -s "https://ghcr.io/token?scope=repository:l3a0/ithildin-runtime:pull" | python3 -c 'import sys,json;print(json.load(sys.stdin)["token"])')`, then fetch the manifest with `curl -s -o /dev/null -w '%{http_code}\n' -H "Authorization: Bearer $t" -H 'Accept: application/vnd.oci.image.index.v1+json, application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.list.v2+json, application/vnd.docker.distribution.manifest.v2+json' https://ghcr.io/v2/l3a0/ithildin-runtime/manifests/<digest>`. A `200` means the package is public. A private package gives no token, so the first command fails and the second prints `401` or `403`. A `404` means the digest is wrong.
4. Record it as a dated line on [#319](https://github.com/l3a0/ithildin-runtime/issues/319).

#### When a Publish run fails

A failed run pages nobody, and shadow stays on the image it last deployed. GitHub emails the person who pushed the commit, where their notification settings send one. Read [the Publish workflow's runs](https://github.com/l3a0/ithildin-runtime/actions/workflows/publish.yml) to see which job failed.

1. **`checks` failed with an error line naming a job.** That job of the commit's `ci.yml` run did not pass. Re-run its failed jobs. If they pass, re-run the `Publish` run's failed jobs within 7 days, which re-runs `checks` and `publish` on the image it built. If they fail again, fix the cause in a pull request, whose merge publishes a new image.
2. **`checks` hit its 50-minute limit, and the last "Waiting for" line names a job.** That job of the `ci.yml` run never finished. Cancel the `ci.yml` run if it is still going, re-run its failed jobs, then re-run the `Publish` run's failed jobs.
3. **`checks` hit its 50-minute limit waiting for "ci.yml's run".** GitHub made no `ci.yml` run for the push, and a manual dispatch of `ci.yml` does not count, because the gate reads push runs only. That commit cannot publish, and the next merge to `main` publishes its own.
4. **`checks` failed after five failed reads of GitHub.** Its error line quotes what `gh` printed. Re-run the `Publish` run's failed jobs.
5. **`checks` failed with any other error line**, such as two `ci.yml` runs for one push. Re-run the `Publish` run's failed jobs once, and if it fails the same way, read the docstring of `scripts/wait_for_checks.py`.
6. **`aws` failed on the role.** The test role's trust does not name `publish.yml`, so apply the bootstrap from `main` as the first subsection above says.
7. **`aws` failed on a queue that does not exist yet.** The run's own error says so. Re-run the job once the merge's `Infra` apply has ended.
8. **`image / wheels` or `image / image` failed.** The same build ran on the pull request, so read the difference between the two logs. A package that lost its wheel fails `--no-build`. Where the log says Amazon's public registry refused the runner and the second build failed too, read that second build's own error. If a host did not serve a file, such as `mirror.gcr.io`, which is Google's copy, re-run the failed jobs, which start on a new runner. Otherwise fix it as any other build failure. [What else the build pins and keeps out](architecture/07-deployment.md#what-else-the-build-pins-and-keeps-out) says why there are two copies.
9. **`publish` failed.** Re-run it. It pushes the same image again, and an attestation for a digest already attested is harmless.
10. **`deploy` failed.** The image is published and attested, and shadow stays on its earlier pin, unless the pin write itself failed. [When a deploy to shadow fails](#when-a-deploy-to-shadow-fails) says what each of its lines asks.

A re-run of failed jobs works for 7 days, while the run keeps the images it built. After that, "Re-run all jobs" builds a new image with a new digest, which the deploy writes as shadow's pin, so never use it on a commit whose digest a rollback has blocked while that commit is still `main`'s head, as [Roll shadow back](#roll-shadow-back) says.

### Deploy each merge to shadow

Each push to `main` that publishes an image also writes it as shadow's pin, through `publish.yml`'s `deploy` job and `scripts/deploy_shadow.py`, whose docstring lists the steps. [Environment rule 1](architecture/07-deployment.md#the-rules-that-keep-the-environments-apart) says why each step is there. The VM reads the pin once a session, so a merge during a session reaches the next one.

The job prints `pass` for each step that passed. A step that fails gets one line naming its number, what it requires and why it failed, such as `step 4 of 9 failed. It requires that the digest is not blocked, but the digest is blocked by a rollback's block record.` A line counting the steps that passed follows it. While the job waits for the apply, it prints which job it waits for. It waits in a step of its own, `Wait for the merge's apply to shadow`, which runs steps 1 to 3 before the job takes the deploy role's credentials, because the wait can outlast the role's one-hour session. A failure there reads as the same step's line. It prints nothing the AWS CLI or `gh` printed, so a failure names the step and never the account.

#### When a deploy to shadow fails

A failed deploy pages nobody, and shadow keeps its earlier pin, so the next session runs the earlier digest. The one exception is a pin write that failed, after which the pin may name either digest, as the table's last step says. Read the `deploy` job of [the Publish workflow's runs](https://github.com/l3a0/ithildin-runtime/actions/workflows/publish.yml). "Re-run failed jobs" on the run's page re-runs `deploy` alone, on the digest `publish` returned.

**Table:** What each failed step of the deploy asks

| The failed step, or what the job's `failed` line says the step requires | What it means | What to do |
| --- | --- | --- |
| `Refuse an empty secret` | The `shadow` environment has no `AWS_SHADOW_DEPLOY_ROLE_ARN` | Set it as step 8 of shadow's [Set it up, before the merge that adds it](#set-it-up-before-the-merge-that-adds-it-1) says, then re-run |
| the commit is a merged pull request's | The commit reached `main` other than as a pull request's squash merge | Nothing. The next merge deploys |
| `Refuse a commit that is not main's head`, or the commit is main's head, or is still main's head | A newer merge reached `main`, or GitHub did not say which commit is `main`'s head | Nothing. The newer merge's own run deploys. Where GitHub did not answer, re-run the job while its commit is still `main`'s head |
| the merge's apply to shadow, where it has one, passed | The `tofu apply (shadow)` job of this push's `Infra` run failed, was cancelled or was skipped | Where it holds a lock, clear it by [Clear a lock a failed apply leaves on shadow](#clear-a-lock-a-failed-apply-leaves-on-shadow), whose last step re-runs the apply. Otherwise re-run it as [Re-run a failed apply on shadow](#re-run-a-failed-apply-on-shadow) says, which re-runs nothing where a newer push that started an `Infra` run has reached `main`. Where it failed at a step that renews the credentials, first wait until 75 minutes have passed since the job's `Apply` step ended, the job's own limit for the rollout, which an image build in that step does not count against. Where it failed at `Read what the plan does to the VM` with an error that the plan deletes, replaces or forgets an address, re-run nothing until the bullet on shadow's VM in [Roll back a bad apply on shadow](#roll-back-a-bad-apply-on-shadow) says to. Where it failed at `Roll the VM out` or `Finish rolling the VM out`, re-run nothing, and clear it as [Clear a failed VM rollout](#clear-a-failed-vm-rollout) says. Where it failed or was cancelled at `Apply` on the VM's image, clear it as [Clear a failed build of the VM's image](#clear-a-failed-build-of-the-vms-image) says. A dispatched `Infra` run does not count, because the deploy reads only the push's own run |
| `configure-aws-credentials` | The deploy role's trust does not name `publish.yml` on `main` in `shadow`. The job takes the role's credentials after its wait for the apply, so this fails only once that wait ends | Apply `infra/shadow/bootstrap` from `main`, as [Change a role's grant or the bucket's settings](#change-a-roles-grant-or-the-buckets-settings) says, then re-run |
| the digest is not blocked, or is still not blocked, with "blocked by a rollback's block record" | A rollback blocked this digest | Nothing, unless the block was a mistake. The owner then lifts it with [`ithildin pin unblock`](#ithildin-pin-unblock---environment-e---digest-d) |
| the digest is not blocked, or is still not blocked, with "could not be read" | S3 refused or failed the read | Re-run once. A second failure means the role's grant or the bucket changed |
| the digest is attested | `gh attestation verify` refused the digest | Re-run once. A second failure means the digest was not signed by `sign.yml` on `main` for this commit, so tell the owner and do not pin it by hand |
| the deploy record exists | S3 refused the record, or could not read back the record already there, or that record names another digest | Re-run once. A record naming another digest cannot come from this job, so tell the owner |
| shadow's pin names the digest | The pin write did not succeed, so the pin may still name the earlier digest, or may name this one where S3 took the write and its answer was lost | Re-run, which writes the same digest |
| No `failed` line, and the job hit its 170-minute limit or was cancelled | The job waited for the push's `tofu apply (shadow)` past its limit, or a newer merge's deploy replaced it while it waited for its turn | Where the push started no `Infra` run, nothing where a newer merge has reached `main`, and otherwise re-run this deploy. Where it started one, once that apply has ended, where it did not pass, clear it as the row for a failed apply says. Where it passed and a newer merge has reached `main`, nothing, because that merge's deploy replaced this one. Where it passed and none has, re-run this deploy |

#### Drill the release's rollback on shadow

Run this once, after the pull request that adds `publish.yml`'s `deploy` job has merged and before the pull request under [#323](https://github.com/l3a0/ithildin-runtime/issues/323) that adds shadow's VM group merges, which starts shadow's sessions, and record the result on [#323](https://github.com/l3a0/ithildin-runtime/issues/323). It drills both routes of [Roll shadow back](#roll-shadow-back) and the one signal of a failed deploy. Read the pin each time with `aws s3 cp s3://ithildin-runtime-shadow/release/pin.json -`, with the shadow account's keys exported as [Reach the shadow account](#reach-the-shadow-account) says.

1. Merge a pull request that changes nothing under `src/`, such as a line of a document. Wait for its `Publish` run to end, and expect the pin to name the digest its `deploy` job printed.
2. Merge the revert of that pull request, which is route 1. Wait for its `Publish` run to end, and expect the pin to name the revert's digest.
3. Roll back by route 2 to step 1's digest, which blocks the revert's. No session has run yet, so step 1's digest qualifies on its deploy record alone. Route 2's last dated line goes on [#323](https://github.com/l3a0/ithildin-runtime/issues/323).
4. Re-run the revert run's `deploy` job alone, from its own re-run button or with `gh run rerun <run> --job <the deploy job's id>`, never "Re-run all jobs", which would build a new digest. Expect `step 4 of 9 failed. It requires that the digest is not blocked, but the digest is blocked by a rollback's block record.`, and GitHub's email on the failed run at the address of the person who re-ran it, where their notification settings send one. A missing email means those settings, which [GitHub's notification settings](https://github.com/settings/notifications) show, before it means a fault, so fix them and re-run the same `deploy` job alone until the email arrives. The drill does not pass without it. Where another merge reached `main` first, the re-run fails at step 2 instead, because the revert is no longer `main`'s head, so start the drill again from step 1. Nobody holds a merge for it.
5. Read the pin and expect step 1's digest, or the digest of a merge that landed since.
6. Record the result on [#323](https://github.com/l3a0/ithildin-runtime/issues/323) naming who saw step 4's email and when. The next merge moves the pin back to `main`'s head.

#### Roll shadow back

Two routes roll shadow back. During a session, take [Roll a release back during a session](#roll-a-release-back-during-a-session)'s first step before either, with its wait for the cancel cutoff before route 2's pin write or route 1's merge, and its rule on when the `rollback` entry is cleared after, because the VM keeps the session's digest until the session ends.

1. **A revert, merged.** Revert the bad pull request in a pull request of its own, once [What no rollback may go past](#what-no-rollback-may-go-past) shows it may be reverted. Its merge builds and deploys a new image, and the bad digest is never `main`'s head again, so no deploy writes it again. This is the route to take where it is fast enough, because it leaves `main` and shadow naming the same code. Once `main`'s ruleset asks a branch to hold the current `main`, the revert merges `main` and waits for CI again after each merge that lands first, so where that is too slow, take route 2 first and let the revert merge after. A release that carries [PR #361](https://github.com/l3a0/ithildin-runtime/pull/361) has no way back to one from before it, because a revert across that merge never applies, as [Roll back a bad apply on shadow](#roll-back-a-bad-apply-on-shadow) says, and `ithildin pin set` refuses a digest from before it. Fix it forward instead. Where the fault is an Ubuntu package the build took from the archive, no revert undoes it, because each build takes the package again. Take route 2, and then merge a `Dockerfile` change that holds the package back before any other merge.
2. **A pin to a digest shadow took, with [`ithildin pin set`](#ithildin-pin-set---environment-e---digest-d---reason-why).** This puts an earlier digest back at once, before a revert can merge.
   1. List the digests shadow has deploy records for, with `aws s3 ls s3://ithildin-runtime-shadow/release/deploys/`, in a tab holding shadow's keys, as [Reach the shadow account](#reach-the-shadow-account) says. Read the one to roll back to with `aws s3 cp s3://ithildin-runtime-shadow/release/deploys/<earlier>.json -`. Its `commit` names the merge that built it, and its `at` when its deploy wrote the record. A deploy can write the record and still fail at the pin, so prefer a digest a session has run, which `aws s3 ls s3://ithildin-runtime-shadow/runs/shadow/` and each run's plan show.
   2. Make the checks the command leaves to a person, as [What no rollback may go past](#what-no-rollback-may-go-past) says, the confinement floor of its `commit` first.
   3. Run `ithildin pin set --environment shadow --digest <earlier> --reason <why>`.
   4. Record the rollback as a dated line on the issue of the fault, naming both digests and no account.

The block `ithildin pin set` writes covers the bad digest alone, and never its commit. Until the revert merges, the bad commit is still `main`'s head, so re-run no job of its `Publish` run but `deploy`, and never "Re-run all jobs", because a rebuild gets a new digest no block covers and the deploy writes it over the rollback. The next merge to `main` also builds a new digest and the deploy writes it as the pin, whatever it carries, so revert or fix the fault before the next merge.

A release from before [PR #814](https://github.com/l3a0/ithildin-runtime/pull/814) holds no `ithildin-after-sweep` program, and shadow's VM runs its evening step on whatever image the pin names. Pinned back past that merge, every evening try fails and pages once an hour until 21:40 New York. So turn the step off for as long as the pin stays back, by [Turn shadow's evening step off and on](#turn-shadows-evening-step-off-and-on), and check each weekday before 18:40 that it is still off, as that section says, because any refresh of shadow's VM turns it back on. The next session's first recover fills each order on the close as before.

Where the earlier digest pins another dead-man schedule or grace, set shadow's check back to it before the next session, as [Set the dead-man check's schedule](#set-the-dead-man-checks-schedule) says.

Rolling shadow back leaves paper's pin as it is, and the promotion job never moves paper's pin to a digest shadow deployed before the one the pin names. So once the `gh run list` command that [Roll paper back](#roll-paper-back) gives shows no run of the promotion job in flight, read paper's pin with `aws s3 cp s3://ithildin-runtime-paper/release/pin.json -` in a tab holding paper's keys, and where it names the bad digest, roll paper back too, as [Roll paper back](#roll-paper-back) says. Where the next merge may still carry the fault, pause promotion with [`ithildin promotion pause`](#ithildin-promotion-pause---reason-why), so paper does not take that merge's digest, then read paper's pin again as that command's step 4 says, and lift the pause once a fix has merged and shadow has run it, as the first rule of [`ithildin promotion resume`](#ithildin-promotion-resume) allows.

#### What no rollback may go past

An older release can halt on data a newer one wrote, or take so long to read it that the host's watchdog kills it. So each merge in the table below bars two things once its condition holds: a pin back to a digest from before it, and a revert of it by route 1. [Rule 6: a rollback is a pin to an earlier digest](architecture/07-deployment.md#rule-6-a-rollback-is-a-pin-to-an-earlier-digest) gives the reasons.

`ithildin pin set` reads what the environment holds and refuses such a digest itself, apart from what a row says it does not check. Check that by hand before a pin back. Nothing checks a revert, so check every row by hand before merging one. On paper, where no earlier digest passes, bring the fix forward instead, by [Bring a fix to a stopped paper account](#bring-a-fix-to-a-stopped-paper-account).

**Table:** The merges no rollback goes past, and when each one binds

| Merge | It bars a rollback past it once | Why |
| --- | --- | --- |
| [PR #363](https://github.com/l3a0/ithildin-runtime/pull/363) | A journal holds a `clear`, `stop_cleared`, `switch_pull`, `switch_clear`, `strategy_off` or `strategy_on` the `ithildin` tool wrote | The first release that reads them |
| [PR #538](https://github.com/l3a0/ithildin-runtime/pull/538) | A journal holds a `switch_pull_named` or `switch_clear_named`, which only `ithildin switch pull` and `ithildin switch clear` write | The first release that reads them |
| [PR #544](https://github.com/l3a0/ithildin-runtime/pull/544) | Paper's journal holds a contract-suite run, a `suite` or `suite_end` | The first release that reads them, as [Rolling paper back after a run](#rolling-paper-back-after-a-run) says |
| [PR #560](https://github.com/l3a0/ithildin-runtime/pull/560) | An account holds a `drill_rest` share or open order | An earlier release does not run `drill_rest`, so it halts every decision on that account. [#561](https://github.com/l3a0/ithildin-runtime/issues/561) tracks the steps that empty the drill first |
| [PR #667](https://github.com/l3a0/ithildin-runtime/pull/667) | A journal holds a `breaker_release`, the record of each release of a breaker's halt | The first release that reads it |
| [PR #737](https://github.com/l3a0/ithildin-runtime/pull/737) | Always for a pin. For a revert, once the environment's switch for [option 2](architecture/07-deployment.md#which-environments-take-the-releases-layer-from-the-image) is on | It is option 2's first release, the first whose image carries the host's files, so with the switch on the pin step refuses an earlier image and no container starts |
| [PR #754](https://github.com/l3a0/ithildin-runtime/pull/754) | A run that holds a format 2 start record is open. Never revert it at all | An earlier release cannot read the record. A fault in it is fixed forward, in a pull request that keeps format 2 readable |
| [PR #845](https://github.com/l3a0/ithildin-runtime/pull/845) | A journal holds more than 2,000 entries | An earlier release reads the journal one entry at a time |
| [PR #868](https://github.com/l3a0/ithildin-runtime/pull/868) | A journal holds more than 5,000 entries, or a page or a halt says it lost or changed an entry | An earlier release skips the journal's checkpoints. `ithildin pin set` does not check for that page or halt |
| [PR #876](https://github.com/l3a0/ithildin-runtime/pull/876) | A journal holds an `outside_fill`, which `ithildin fill confirm` writes | The first release that reads it |
| [PR #881](https://github.com/l3a0/ithildin-runtime/pull/881) | A journal holds any `lost`, the record that the platform gave up on an order whose request got no answer | The first release that reads a `lost` of an order for the day, and the entry does not say which kind of order it names |
| [PR #896](https://github.com/l3a0/ithildin-runtime/pull/896) | A journal holds a `disputed_fill`, the second content of a fill the broker sent twice | An earlier release does not count a `clear` that ended the dispute, so it halts, as [End a fill in dispute](#end-a-fill-in-dispute) says. The entry does not say whether a `clear` ended it |
| [PR #921](https://github.com/l3a0/ithildin-runtime/pull/921) | A journal holds a `close`, the plan of a close after a broker's trade | The first release that reads it. A pin back to a release that reads it and writes none, or a revert of [PR #932](https://github.com/l3a0/ithildin-runtime/pull/932) alone, leaves a close under way unfinished with no page about it, and [Rule 6](architecture/07-deployment.md#rule-6-a-rollback-is-a-pin-to-an-earlier-digest) says what happens to its position |
| [PR #936](https://github.com/l3a0/ithildin-runtime/pull/936) | Paper's journal holds a `sample_opened` or `sample_ended`, the opening or end of a registered sample | The first release that checks a sample's limits. The release of [PR #924](https://github.com/l3a0/ithildin-runtime/pull/924) reads both entries and stops no strategy that reached its limit |
| [PR #893](https://github.com/l3a0/ithildin-runtime/pull/893) | An order for the closing auction is in doubt, until a lookup settles it or the owner rules | An earlier release can give up an order the broker showed, as [Check the orders in doubt before a pin back](#check-the-orders-in-doubt-before-a-pin-back) says. `ithildin pin set` does not check it |
| [PR #781](https://github.com/l3a0/ithildin-runtime/pull/781) | A component's restart switch reads `off` | An earlier release's execution ignores its switch, and so does every other component's unit where the environment's switch for [option 2](architecture/07-deployment.md#which-environments-take-the-releases-layer-from-the-image) is on. So the component a person is holding down restarts. `ithildin pin set` does not check it |
| [PR #789](https://github.com/l3a0/ithildin-runtime/pull/789) | Paper's caps hold `"whitelist_read": false` | An earlier release ignores the field, so it halts at every decision while Alpaca refuses the request. `ithildin pin set` does not check it |
| The merge that added the stress record the caps' `stress_vintage` names | Always, until a person [moves the caps' two fields back](#raise-the-stress-move) | An earlier release does not hold the record, so it halts every order. `ithildin pin set` does not check it |
| The confinement floor, the latest fix to what a container may do | Always for a pin, whatever the environment's switch for option 2. For a revert, unless the fix itself is meant to go | A digest from before it undoes the fix. `ithildin pin set` does not check it until [#728](https://github.com/l3a0/ithildin-runtime/issues/728) builds the floor |

##### Check the orders in doubt before a pin back

A release from before [PR #893](https://github.com/l3a0/ithildin-runtime/pull/893) can give up a closing-auction order the broker showed, and no later release says so. It checks neither the stored reads of the broker nor the broker's answer to the submit, and the `lost` it writes replays with no halt and no page. So before a pin back past that merge, or a revert of it, run `ithildin status --account <a>` and read its line that starts `orders in doubt:`.

1. **`none`, or orders for the day alone:** this warning does not hold the pin.
2. **An order for the closing auction:** leave the pin where it is until a lookup settles the order or the owner rules that the pin may move. On paper, look the order up on the broker's site.
3. **`not known`:** the journal could not be read, so the pin waits until the line can be read or the owner rules that the pin may move. On paper, look at the broker's site for each order for the closing auction.

##### Check the confinement floor before a pin back

Whatever an environment's switch for option 2, never pick a digest whose commit does not contain the confinement floor. The floor is the merge commit of the latest confinement fix, or `25dc1185`, the merge of [PR #737](https://github.com/l3a0/ithildin-runtime/pull/737) that is option 2's first release, while no fix has merged since it. `ithildin pin set` refuses a digest from before `25dc1185` and knows no later fix, so while [#728](https://github.com/l3a0/ithildin-runtime/issues/728)'s floor is unbuilt this check by hand is what keeps a rollback from undoing one. While the switch is off, the VM apply installs each container's unit, so a pin back changes no confinement then. A digest below the floor would still undo a fix once the switch turns on, so the rule holds either way.

1. **Find the floor.** A confinement fix is a merged pull request that changes or retires a container the base already holds, in a flag of its `docker run` line that sets its user, its capabilities, its privileges, its root, its network, its namespaces or its mounts. A new container is not one, and a revert of a fix is one. In a checkout after `git fetch origin`, list the merges that could hold one with the command below, and read each one's diff for such a flag. The newest that changes one is the floor. Where none does, the floor is `25dc1185`.
2. **Read the digest's commit.** On shadow it is the `commit` of `release/deploys/<digest>.json` in `ithildin-runtime-shadow`, as route 2 reads it. On paper it is the `commit` of `release/promotions/<digest>.json` in `ithildin-runtime-paper`.
3. **Check it.** Take the digest only where the second command prints `contains the floor`. It prints nothing for a digest below the floor, and `fatal:` for a commit the checkout lacks, and either means the digest fails.

```bash
git log --first-parent --format='%h %s' 25dc1185..origin/main -- 'host/*/systemd/*.service' src/ithildinruntime/runtime/units.py
```

```bash
git merge-base --is-ancestor <floor commit> <digest's commit> && echo 'contains the floor'
```

Where no recorded digest passes, as when the bad release is the latest confinement fix itself, no pin back is open. Fix forward in a pull request that keeps the fix. A revert by route 1 undoes the fix as a pin back would, so merge one only where the fix itself is meant to go.

##### List what a journal holds before a revert

Run these for each account the environment holds, with that environment's keys exported. The first copies the journal, the second prints each kind it holds with its count, and the third counts the entries. A sync that ends with an error, a command that prints one, or a count of 0 gives no answer, so the merge waits.

```bash
aws s3 sync s3://ithildin-runtime-<e>/journal/<a>/ ./journal-<a> --exclude 'checkpoints/*'
```

```bash
grep -rhoE '"kind":"[a-z_]+"' ./journal-<a>/ | sort | uniq -c
```

```bash
ls ./journal-<a>/ | wc -l
```

##### What an earlier release does on a long journal

A release from before [PR #845](https://github.com/l3a0/ithildin-runtime/pull/845) reads the journal one entry at a time. Past about 2,300 entries, by estimate, the host's watchdog kills a process that has to read the journal during a session, and does so again after each restart. No order is then sent, and a pull of the kill switch cancels nothing. On a day when S3 answers slowly that can start at about 1,150 entries, and after the run's stop it starts there on any day. So take from a pull's line whether to cancel at the broker's console, as [Every kill switch pull in these steps](#every-kill-switch-pull-in-these-steps) says.

A release from between [PR #845](https://github.com/l3a0/ithildin-runtime/pull/845) and [PR #868](https://github.com/l3a0/ithildin-runtime/pull/868) reads each entry from its own key, 16 at a time. By estimate the watchdog kills it after the run's stop past about 5,800 entries, and during a session past about 11,700. On a day when S3 answers slowly each can start at about half that.

A journal grows by about 155 entries a session. So a release put back under either limit may run until the journal passes it, and the fix goes forward before then. On paper the fix gets there while the kill switch stays pulled, by [Bring a fix to a stopped paper account](#bring-a-fix-to-a-stopped-paper-account). The rollback's pause on promotion is lifted for it, before the journal passes the limit.

##### When a journal lost or changed an entry

Once a page or a halt says so, go back to no release from before [PR #868](https://github.com/l3a0/ithildin-runtime/pull/868) at any count, and run no `ithildin` command on that account from a checkout of an older commit. The older code does not read the checkpoint that shows the loss. Where the newest entries are gone, it reads a book that may lack a fill or a halt, and may write its next entry at the lost number. Where an older entry is gone or fails a check, it halts. Fix forward. `ithildin pin set` does not hold this rule. It refuses a journal with a gap or a broken link, but it can miss a lost newest entry, or one lost and then written again at the same number. So a move it makes does not show that the journal is whole.

##### Going forward again past the release that first reads a day order's `lost`

Going forward again past [PR #881](https://github.com/l3a0/ithildin-runtime/pull/881) can halt an account. An older release can give up an order as `lost` although an earlier `row_cancel` or `unmatched_order` entry shows the broker had it, and it can then trade on as if the order was never sent. Every release that holds [PR #881](https://github.com/l3a0/ithildin-runtime/pull/881) halts on such a `lost`, for a reason that holds the words `so the broker had it`. Its kill switch cancels nothing while the journal does not replay. Where that halt comes, change no pin, on paper cancel each working order on the broker's own site, and tell the owner.

##### An open run whose start records an earlier release cannot read

A run counts as open while it is dated today or yesterday in UTC and has no `stop.json`, as `release_check.open_starts` reads it. Pinned back past [PR #754](https://github.com/l3a0/ithildin-runtime/pull/754) while such a run holds a format 2 start record, a release's supervisor reads an earlier run's unsettled order as one to halt at once, which fails closed. A laptop's checkout from before that merge refuses the journal entry of `ithildin switch pull` and `strategy off` against such a run, though each still writes its stop, and refuses `switch clear`, `strategy on` and `clear`. Its `ithildin status` cannot read the run's start records. So update a laptop's checkout before running a command against a release that holds one.

##### Block a digest by hand

`ithildin pin set` blocks only the digest it replaces. Where a digest that no pin names has to be blocked, as in [Recover from a compromised build](#recover-from-a-compromised-build), the owner writes its record by hand, with the environment's keys exported.

1. Write a file outside the repository holding `{"format": 1, "digest": "<bad>", "replaced_by": "none", "at": "<UTC time>", "by": "owner", "why": "<reason>"}`, with the time as `2026-12-01T20:30:00Z`. Those are the fields `ithildin pin set` writes, with the caller's ARN as `by` and the new digest as `replaced_by`. A block no pin move wrote says `none` there.
2. Run `aws s3api put-object --bucket ithildin-runtime-<e> --key release/blocked/<bad>.json --body <file> --if-none-match '*'`. An answer of `PreconditionFailed` means the digest is blocked already, which is fine. That block keeps its own words, so name the digest and its fault on the fault's issue, or in the owner's own notes, where a later lift looks for them.

### Apply main's ruleset after it changes

`.github/rulesets/default.json` states the rules `main`'s ruleset asks for, such as which checks a pull request must pass and that it must pass them against the current `main`. A merge that changes the file changes nothing on GitHub. The live ruleset changes only when the owner runs `scripts/setup-repo.sh` again, which writes the whole file over the ruleset of the same name. Agents never run it.

1. Once the pull request that changes the file has merged, run `git pull` in a checkout of `main`.
2. Save the live ruleset before anything writes it, in a folder outside the repository. Find its id with `gh api repos/l3a0/ithildin-runtime/rulesets --jq '.[] | select(.name == "Default") | .id'`, and save it with `gh api repos/l3a0/ithildin-runtime/rulesets/<id> > ruleset-before.json`. Compare its `name`, `target`, `enforcement`, `conditions`, `rules` and `bypass_actors` with the file, and go on only once each difference is one the merged pull request made. To put any field back later, send the saved copy with `jq '{name, target, enforcement, conditions, rules, bypass_actors}' ruleset-before.json | gh api --method PUT repos/l3a0/ithildin-runtime/rulesets/<id> --input -`.
3. Run `DRY_RUN=1 scripts/setup-repo.sh l3a0/ithildin-runtime`, and expect `updating ruleset 'Default' (id <id>)`. A line that says `creating ruleset` means GitHub holds no ruleset of that name, so stop and read the names `gh api repos/l3a0/ithildin-runtime/rulesets --jq '.[].name'` lists before going on. Read the rest of what it would send too, because the real run also writes the labels and environments the script owns, and go on only once each write is explained.
4. Run `scripts/setup-repo.sh l3a0/ithildin-runtime`, and expect it to end with `Done with the GitHub side.` The `updating ruleset` line prints before the write, so an error from `gh` right after it means the write failed, and the run stops there. The ruleset is the script's first write, so a stop at any later line leaves the ruleset written. [Add paper's VM change role and the paper-vm environment](#add-papers-vm-change-role-and-the-paper-vm-environment) has a table of what each stop means.
5. Read the rule back with `gh api repos/l3a0/ithildin-runtime/rulesets/<id> --jq '.rules[] | select(.type == "required_status_checks") | .parameters.strict_required_status_checks_policy'`, with the id from step 2, and expect `true`.
6. Record the run as a dated line on the issue of the pull request that changed the file.

#### What the up-to-date rule asks of each pull request

Once the rule is on, every open pull request shows "This branch is out-of-date with the base branch" after each merge to `main`. Merge `main` into it, wait for its checks to pass again, then merge it.

The admin role's bypass skips this rule along with every other rule of the ruleset. A merge needs that bypass while the ruleset's review rule asks for an approval from someone other than the last pusher, because the owner and agents share one login. So GitHub's merge box still offers to merge past the out-of-date mark. Merging past it is what let two pull requests turn `main` red on 2026-12-10, so bring the branch up to date first.

Where shadow must leave a bad release faster than CI allows, put an earlier digest back by route 2 of [Roll shadow back](#roll-shadow-back), which needs no merge, and let the revert merge after. Never merge past a failed or missing check through the bypass. Publish does not run or wait for every check the ruleset requires, `units` among them, so such a merge can publish its image and deploy it to shadow.

#### Turn the up-to-date rule off again

The owner takes both routes and the drill, as with the apply itself.

1. **At once.** Under the repository's Settings, Rules, Rulesets, open `Default`, untick "Require branches to be up to date before merging", and save. Read it back as step 5 above says, with the id from `gh api repos/l3a0/ithildin-runtime/rulesets --jq '.[] | select(.name == "Default") | .id'`, and expect `false`. Record it as a dated line on the issue. GitHub and the file now disagree, so then take the second route, which brings the file back in line.
2. **Through a pull request.** Merge a revert of the flag in `.github/rulesets/default.json`, then take steps 1 to 6 above, expecting `false` in step 5.

Drill the first route once, right after the first apply: untick the box, read back `false`, tick it again, read back `true`, and record both reads on the issue.

### Check GitHub's settings against the repository

`main`'s ruleset and the deploy environments decide who can change what an environment runs, and a change made by hand under the repository's Settings leaves no trace in the repository. `CHECK=1 scripts/setup-repo.sh` compares GitHub's settings with what the repository commits, and writes nothing.

1. **The ruleset.** Every field of `.github/rulesets/default.json` must equal the live ruleset's, and the live ruleset must return its bypass list. A bypass list left out means the login cannot change the ruleset, so the check cannot see who bypasses it, and it reports that as a difference.
2. **Each environment the script makes**, `github-pages`, `test`, `shadow`, `paper`, `paper-promotion`, the three drift environments and `paper-vm`. Each must exist, name no required reviewer and no wait timer, and admit `main` alone through a custom branch policy.

GitHub returns a ruleset's bypass list only to a login that may change the ruleset, and no workflow's token may, so the owner runs the check under their own `gh` login. It does not check the labels, CodeQL or Pages.

#### When to run it

1. After every run of `scripts/setup-repo.sh`, to read back what it wrote.
2. After any change by hand under Settings, such as the first route of [Turn the up-to-date rule off again](#turn-the-up-to-date-rule-off-again), which leaves GitHub and the file apart until its second route merges.
3. Before the Live step, so the owner switches on a repository whose settings match what it commits.

#### Run it

1. In a checkout of `main`, run `git pull`.
2. Run `CHECK=1 scripts/setup-repo.sh l3a0/ithildin-runtime`.
3. Expect it to end with `no difference: ruleset 'Default' and 9 environments match what the repository commits`, and exit with code 0.
4. Otherwise it prints one `difference:` line for each setting that differs or could not be read, then a count, and exits with code 1. Where the change by hand was meant, merge a pull request that commits it, then run the script. Otherwise put GitHub back. Running the script, as [Apply main's ruleset after it changes](#apply-mains-ruleset-after-it-changes) says, puts back the ruleset, an environment that is missing, a branch rule or policy for `main` that is missing, and removes a required reviewer from `paper-vm`. It removes nothing else, so a reviewer on any other environment, a wait timer, a rule for protected branches or a policy for another branch is removed by hand, under the repository's Settings, Environments. A line saying a setting could not be read means `gh` failed or GitHub refused, so run the check again once `gh auth status` shows the owner's login.
5. Record the result as a dated line on the issue that asked for the run, or on the pull request whose change it reads back. Give the count and the setting each line names, never the values it prints, because the issue is public and GitHub shows the ruleset's bypass list only to an administrator.
