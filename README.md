# ithildin-runtime

[![CI](https://github.com/l3a0/ithildin-runtime/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/l3a0/ithildin-runtime/actions/workflows/ci.yml?query=branch%3Amain)

A systematic trading platform built after the one Rishi Narang outlines in
*Inside the Black Box* (3rd ed., Wiley, 2024). One runtime runs backtest, paper
and live trading, so what is tested is what runs live.

## Status

Only `core`, the types and shared code every module imports, the two stores, the two read-only buckets, the two queues, the two clocks, the sampler that asks the time servers, the alerts and the reader of the VM's memory and CPU in `adapters`, the journal's writer and reader, what an entry holds, an order's states and the book the entries replay to in `journal`, the daily bars and the quotes of `data`, the alpha model of the first strategy in `alpha`, the transaction cost model in `cost`, the risk gate, the risk model and its stage in `risk`, the sizing of a target and its stage in `portfolio`, the one path an order takes to a broker, the simulated broker and the recover stage, which compares the journal's book with the broker's account, in `execution`, and in `runtime` the receive loop, each worker's entry point and its command, the last of which builds a broker only for a backtest over a folder, the supervisor with the hold after an unclean stop, and the commands that measure a stress move, count quote refusals and work out a strategy's gap terms, are built so far. The first milestone is a walking skeleton that runs in
shadow mode and trades on Alpaca's paper account, and [its issue](https://github.com/l3a0/ithildin-runtime/issues/4) says what it must leave usable and how
its tests show it works.

## Where things live

- [CLAUDE.md](CLAUDE.md) holds the hard limits and the rules agents work by.
- [docs/team-charter.md](docs/team-charter.md) holds the team's roles, the
  lifecycle from plan to operate, and why the MVP is a walking skeleton.
- [docs/design.md](docs/design.md) holds the premise and the reasoning.
- [docs/architecture/](docs/architecture/00-README.md) draws how slice 1's modules
  fit together, as diagrams, one page per section of the arc42 template.
- [docs/what-a-person-runs.md](docs/what-a-person-runs.md) holds the command line
  tool the owner and the operator run, how an alarm leads to a command, the
  command that measures a stress move, the one that counts how often
  recorded quotes would be refused, and the one that works out a strategy's gap terms.
- [docs/research-log.md](docs/research-log.md) holds what research on past data
  tried and found, with each rule written before its figures. The code is in
  [research/](research/), which no release ships.
- [docs/halts-and-drills.md](docs/halts-and-drills.md) holds the steps of a sort
  and every drill.
- [infra/](infra/) holds the test, shadow and paper environments' OpenTofu
  configuration, which [.github/workflows/infra.yml](.github/workflows/infra.yml)
  checks on every pull request, as the required `infra` check. After a merge that
  changes it, the workflow applies `infra/test`, `infra/shadow` and
  `infra/paper`. The owner applies each environment's bootstrap, and shadow's and
  paper's buckets, from the laptop, as
  [docs/what-a-person-runs.md](docs/what-a-person-runs.md) says.
- The issue tracker holds the scope of everything unbuilt.
- The [build board](https://l3a0.github.io/ithildin-runtime/) shows what is
  in flight and what to take next, rebuilt from the tracker.

The repo started from [repo-template](https://github.com/l3a0/repo-template),
and will share code with its siblings through
[ithildin-core](https://github.com/l3a0/ithildin-core) once it has code to share.

## Running the checks locally

`.python-version` pins the exact Python release the image and CI's runner jobs run. A uv
too old to know that release, and with no newer uv having installed it before, refuses
`uv sync` with "No interpreter found". uv 0.11.2 does not know it and uv 0.13.9 does, so
upgrade with `brew upgrade uv` or `uv self update`, whichever installed it.

```bash
uv sync --dev
uv run ruff check
uv run ruff format --check
uv run pytest -n 4 --dist loadgroup -m "not aws"
```

`-m "not aws"` runs every test the three jobs a pull request runs between them,
which suits the check before a push. `-n 4` splits them across four processes
with pytest-xdist. A plain `uv run pytest` runs the default selection one test at
a time, which suits running one file or one test, and `-p no:xdist` for a
debugger. Four workers leave room on a
shared laptop, and CI's `-n auto` starts one per CPU core, which is four on its
arm64 runners. `--dist loadgroup` keeps
the modules that read the replication's run on one worker, so a cold run builds
it once. That run is kept under `.pytest_cache` between runs and is built again
whenever its code, its files, Python or the machine change. `pytest --cache-clear`
removes it. CI keeps its own copies in GitHub's cache, under keys that start
`replication-`, and the command below removes them. No one needs to run it,
because a copy whose key does not match is built again anyway.

```bash
gh cache list -R l3a0/ithildin-runtime --key replication- --limit 1000 --json id --jq '.[].id' | xargs -r -n1 gh cache delete -R l3a0/ithildin-runtime
```

markdownlint has no Python package, so it runs in CI rather than locally. The
prose checks it cannot do run in the test suite.

The cases marked `aws` run against the test environment in AWS, so the default
run leaves them out and only `publish.yml`'s `aws` job runs them, on a push to `main`.
The default run leaves test 1 out too, which takes minutes. `uv run pytest -m replication`
runs it, and its sessions once more at the strategy's own costs, as `ci.yml`'s `replication` job does on every pull request.
It leaves out the slowest data tests too, marked `slow_data`.
`uv run pytest -n 4 --dist loadgroup -m slow_data` runs them, as `ci.yml`'s
`slow-data` job does on every pull request.

The OpenTofu checks need OpenTofu 1.13 and no AWS credential.

```bash
tofu fmt -check -recursive infra/
tofu -chdir=infra/test/bootstrap init -backend=false && tofu -chdir=infra/test/bootstrap test
tofu -chdir=infra/test init -backend=false && tofu -chdir=infra/test test
tofu -chdir=infra/modules/bootstrap init -backend=false && tofu -chdir=infra/modules/bootstrap test
tofu -chdir=infra/modules/bucket init -backend=false && tofu -chdir=infra/modules/bucket test
tofu -chdir=infra/modules/routes init -backend=false && tofu -chdir=infra/modules/routes test
tofu -chdir=infra/modules/session_ready init -backend=false && tofu -chdir=infra/modules/session_ready test
tofu -chdir=infra/modules/vm init -backend=false && tofu -chdir=infra/modules/vm test
tofu -chdir=infra/shadow/bootstrap init -backend=false && tofu -chdir=infra/shadow/bootstrap validate
tofu -chdir=infra/shadow/bucket init -backend=false && tofu -chdir=infra/shadow/bucket test
tofu -chdir=infra/shadow init -backend=false && tofu -chdir=infra/shadow test
tofu -chdir=infra/paper/bootstrap init -backend=false && tofu -chdir=infra/paper/bootstrap validate
tofu -chdir=infra/paper/bucket init -backend=false && tofu -chdir=infra/paper/bucket test
tofu -chdir=infra/paper init -backend=false && tofu -chdir=infra/paper test
tofu -chdir=infra/paper/vm init -backend=false && tofu -chdir=infra/paper/vm test
```
