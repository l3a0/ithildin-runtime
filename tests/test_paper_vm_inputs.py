"""Whether a push asks the owner to approve paper's VM job, `infra/ci/paper_vm_inputs.py`."""

from __future__ import annotations

import importlib.util
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location(
    "paper_vm_inputs", ROOT / "infra" / "ci" / "paper_vm_inputs.py"
)
assert _SPEC is not None and _SPEC.loader is not None
inputs = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = inputs
_SPEC.loader.exec_module(inputs)

WORKFLOW = yaml.safe_load((ROOT / ".github" / "workflows" / "infra.yml").read_text())
JOB = WORKFLOW["jobs"]["paper-vm-inputs"]
STEP = "Read whether the push changes a file paper's VM reads"


@pytest.mark.parametrize(
    "path",
    [
        "infra/paper/vm/vm.tf",
        "infra/paper/vm/.terraform.lock.hcl",
        "infra/modules/vm/vm_start.sh.tftpl",
        "infra/modules/vm/vm_image.tf",
        "host/ithildin_host.py",
        "host/ithildin_provision.py",
        "host/paper/machine.toml",
        "host/paper/systemd/ithildin-hook.service",
        # The VM fetches every file under host/paper/, whatever it is called.
        "host/paper/README.md",
        "host/paper/tests/x",
        ".ubuntu-version",
        ".github/workflows/infra.yml",
    ],
)
def test_a_file_paper_s_vm_reads_runs_its_job(path: str) -> None:
    assert inputs.changes([path])


@pytest.mark.parametrize(
    "path",
    [
        # Shadow's rollback to a capacity of 0 edits the module's test, which no plan reads.
        "infra/modules/vm/tests/vm.tftest.hcl",
        "infra/modules/vm/tests/rendered/start_up.txt",
        "infra/paper/vm/tests/paper_vm.tftest.hcl",
        "infra/modules/vm/README.md",
        "infra/shadow/vm.tf",
        "infra/paper/main.tf",
        "infra/paper/routes.json",
        "infra/ci/vm_rollout.py",
        "host/shadow/machine.toml",
        "host/ci/systemd/x.service",
        "host/ithildin_host.py.orig",
        "docs/what-a-person-runs.md",
        "src/ithildinruntime/core/keys.py",
        ".github/workflows/ci.yml",
    ],
)
def test_a_file_paper_s_vm_does_not_read_asks_nothing(path: str) -> None:
    assert not inputs.changes([path])
    assert inputs.changes([path, "host/paper/machine.toml"])


def test_the_list_is_what_paper_s_vm_plan_reads() -> None:
    """Each place infra/paper/vm reads from, by its own configuration and the module's."""
    paper = "\n".join(p.read_text() for p in sorted((ROOT / "infra/paper/vm").glob("*.tf")))
    module = "\n".join(p.read_text() for p in sorted((ROOT / "infra/modules/vm").glob("*.tf")))
    assert 'source = "../../modules/vm"' in paper
    assert re.search(r'host_root\s*=\s*"\$\{path\.module\}/\.\./\.\./\.\./host"', paper)
    assert '"ithildin_host.py", "ithildin_provision.py"' in paper
    assert 'fileset("${local.host_root}/paper", "**")' in paper
    assert 'file("${path.module}/../../../.ubuntu-version")' in module
    # The module reads nothing outside its own folder but the Ubuntu release, and its
    # templates sit in that folder.
    assert set(re.findall(r'\$\{path\.module\}/([^"]*)', module)) == {
        "../../../.ubuntu-version",
        "vm_image.sh.tftpl",
        "vm_image_check.sh.tftpl",
        "vm_image.yml.tftpl",
        "vm_start.sh.tftpl",
    }
    assert inputs.PATHS == (
        "infra/paper/vm/",
        "infra/modules/vm/",
        "host/ithildin_host.py",
        "host/ithildin_provision.py",
        "host/paper/",
        ".ubuntu-version",
        ".github/workflows/infra.yml",
    )


def test_the_job_holds_no_token_and_hands_its_answer_on() -> None:
    assert JOB["permissions"] == {"contents": "read"}
    assert "environment" not in JOB
    assert JOB["outputs"]["changed"] == "${{ steps.read.outputs.changed }}"
    assert JOB["steps"][0]["with"]["fetch-depth"] == 0


def _git(folder: Path, *argv: str) -> str:
    ran = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *argv],
        cwd=folder,
        capture_output=True,
        text=True,
        check=True,
    )
    return ran.stdout.strip()


def _commit(folder: Path, path: str) -> str:
    (folder / path).parent.mkdir(parents=True, exist_ok=True)
    (folder / path).write_text(f"{path}\n")
    _git(folder, "add", "-A")
    _git(folder, "commit", "-qm", path)
    return _git(folder, "rev-parse", "HEAD")


def run_step(folder: Path, event: str, before: str, after: str, paper_vm: str = "") -> str:
    """The job's own step, under bash, in a history of its own."""
    out = folder / "github_output"
    out.write_text("")
    script = (ROOT / "infra" / "ci" / "paper_vm_inputs.py").read_text()
    (folder / "infra" / "ci").mkdir(parents=True, exist_ok=True)
    (folder / "infra" / "ci" / "paper_vm_inputs.py").write_text(script)
    subprocess.run(
        [
            "bash",
            "-e",
            "-o",
            "pipefail",
            "-c",
            next(s for s in JOB["steps"] if s.get("name") == STEP)["run"],
        ],
        cwd=folder,
        env={
            "PATH": f"{Path(sys.executable).parent}:/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
            "EVENT": event,
            "BEFORE": before,
            "AFTER": after,
            "PAPER_VM": paper_vm,
            "GITHUB_OUTPUT": str(out),
            "GITHUB_STEP_SUMMARY": str(folder / "summary"),
        },
        check=True,
        capture_output=True,
        text=True,
    )
    (line,) = out.read_text().splitlines()
    return line.removeprefix("changed=")


def test_the_step_reads_the_whole_push(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q")
    first = _commit(tmp_path, "docs/a.md")
    docs = _commit(tmp_path, "docs/b.md")
    assert run_step(tmp_path, "push", first, docs) == "false"
    _commit(tmp_path, "host/paper/machine.toml")
    last = _commit(tmp_path, "docs/c.md")
    # A push of several commits counts each, not only its last.
    assert run_step(tmp_path, "push", docs, last) == "true"
    assert run_step(tmp_path, "push", last, last) == "false"


def test_a_dispatch_runs_the_job_unless_it_says_false(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q")
    only = _commit(tmp_path, "docs/a.md")
    # The owner's dispatch names nothing, or takes the default, and runs the job.
    assert run_step(tmp_path, "workflow_dispatch", "", only) == "true"
    assert run_step(tmp_path, "workflow_dispatch", "", only, paper_vm="true") == "true"
    # infra/ci/apply_retry.py says false where paper's VM job does not wait for the window.
    assert run_step(tmp_path, "workflow_dispatch", "", only, paper_vm="false") == "false"
    # A push reads the diff, whatever the input says.
    assert run_step(tmp_path, "push", only, only, paper_vm="true") == "false"


def test_the_dispatch_input_defaults_to_running_the_job() -> None:
    paper_vm = WORKFLOW[True]["workflow_dispatch"]["inputs"]["paper_vm"]
    assert (paper_vm["type"], paper_vm["default"], paper_vm["required"]) == ("boolean", True, False)
    step = next(s for s in JOB["steps"] if s.get("name") == STEP)
    assert step["env"]["PAPER_VM"] == "${{ inputs.paper_vm }}"


def test_a_push_whose_earlier_head_the_history_lacks_runs_the_job(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q")
    only = _commit(tmp_path, "docs/a.md")
    assert run_step(tmp_path, "push", "0" * 40, only) == "true"
    assert run_step(tmp_path, "push", "f" * 40, only) == "true"
