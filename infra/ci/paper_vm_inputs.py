"""Say whether a push changes a file paper's VM reads, so its job runs only then.

.github/workflows/infra.yml's `tofu apply (paper VM)` job holds paper's VM change role, which
can reach paper's broker key, so it runs only where a push can change paper's VM. So the
unprivileged job before it
reads the push's changed paths, one a line on standard input, as `git diff --name-only`
prints them, and prints `true` where one is a file paper's VM plan reads and `false`
otherwise. A manual dispatch from `main` runs the job without asking this.

The files are those `infra/paper/vm` plans from: its own configuration, `infra/modules/vm`,
the host files the VM fetches, `.ubuntu-version`, which the image's parent is held to, and
the workflow itself. A test or a Markdown file under `infra/` changes no plan, and a test of
the module holds shadow's capacity, so shadow's rollback to a capacity of 0 does not run paper's
VM job. Every file under `host/paper/` counts, since the VM fetches each.
tests/test_paper_vm_inputs.py holds the list to infra/paper/vm's own reads.

Usage: `git diff --name-only <before> <after> | python3 infra/ci/paper_vm_inputs.py`
"""

from __future__ import annotations

import sys
from collections.abc import Iterable

# Each file, or each folder ending in a slash, whose change reaches paper's VM plan.
PATHS = (
    "infra/paper/vm/",
    "infra/modules/vm/",
    "host/ithildin_host.py",
    "host/ithildin_provision.py",
    "host/paper/",
    ".ubuntu-version",
    ".github/workflows/infra.yml",
)


def read_by_the_plan(path: str) -> bool:
    """Whether a change to this path can change paper's VM plan."""
    # The VM fetches every file under host/paper/, a test or a Markdown file included.
    if path.startswith("infra/") and (path.endswith(".md") or "/tests/" in path):
        return False
    return any(path.startswith(p) if p.endswith("/") else path == p for p in PATHS)


def changes(paths: Iterable[str]) -> bool:
    return any(read_by_the_plan(p) for p in paths)


def main() -> int:
    print("true" if changes(line.strip() for line in sys.stdin if line.strip()) else "false")
    return 0


if __name__ == "__main__":
    sys.exit(main())
