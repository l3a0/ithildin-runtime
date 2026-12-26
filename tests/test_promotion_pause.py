"""`ithildin promotion pause` and `resume`, for #645: the pause on promotion to paper.

Each case runs the tool's `main` against a store in memory, so what the command writes is what
`runtime.promotion.not_paused` then reads, and the refusals a bucket's policy makes are a
stand-in store's answers.
"""

from __future__ import annotations

import io
import json
import re
from datetime import UTC, datetime
from pathlib import Path

import pytest

from ithildinruntime.core import StoreError, promotion_pause_key
from ithildinruntime.runtime import ithildin, promotion
from ithildinruntime.runtime.ithildin import pauses
from ithildinruntime.runtime.ithildin.clears import Tools
from ithildinruntime.runtime.ithildin.pauses import paper_account
from ithildinruntime.runtime.promotion import Reason, Refused
from tests.support.journals import BY, Memory

NOW = datetime(2026, 12, 15, 22, 0, tzinfo=UTC)
KEY = promotion_pause_key()
WHO = "assumed-role/owner/session"


class Hub:
    def merge_commit(self, pull_request: int) -> str | None:
        raise AssertionError("a pause reads no GitHub")

    def contains(self, commit: str, reader: str) -> bool:
        raise AssertionError("a pause reads no GitHub")


def run(store: Memory, *argv: str, caller=lambda: BY):
    out, err, reached = io.StringIO(), io.StringIO(), []

    def tools(place) -> Tools:
        reached.append(place.name)
        return Tools(store, caller, Hub(), lambda: NOW)

    code = ithildin.main(["promotion", *argv], tools=tools, out=out, err=err)
    return code, out.getvalue(), err.getvalue(), reached


def test_a_pause_is_written_to_paper_s_bucket_with_who_when_and_why() -> None:
    store = Memory()
    code, out, err, reached = run(store, "pause", "--reason", "rolled back a fault")
    assert (code, err) == (ithildin.DONE, "")
    assert reached == ["paper1"] == [paper_account().name]
    assert json.loads(store.blobs[KEY]) == {
        "format": 1,
        "by": BY,
        "at": "2026-12-15T22:00:00Z",
        "why": "rolled back a fault",
    }
    assert f"paused promotion to paper at {KEY}, by {WHO}" in out
    assert "Every promotion run that reaches the pause check refuses, for promotion-paused" in out
    # What the command wrote is what the promotion job refuses on.
    with pytest.raises(Refused) as refused:
        promotion.not_paused(store)
    assert refused.value.reason is Reason.PAUSED


def test_a_second_pause_writes_nothing_and_says_who_set_the_first() -> None:
    store = Memory()
    run(store, "pause", "--reason", "first")
    before = dict(store.blobs)
    code, out, _, _ = run(store, "pause", "--reason", "second", caller=lambda: "arn:aws:sts::1:x/y")
    assert code == ithildin.DONE and store.blobs == before
    assert (
        f"nothing to do: a pause stands, set by {WHO} at 2026-12-15T22:00:00Z, because first" in out
    )


@pytest.mark.parametrize("argv", [["pause"], ["pause", "--reason", "  "]])
def test_a_pause_needs_a_reason(argv: list[str]) -> None:
    store = Memory()
    code, _, err, _ = run(store, *argv)
    assert code == ithildin.USAGE and KEY not in store.blobs
    assert err.startswith("ithildin: ")


def test_a_resume_lifts_the_pause_and_says_who_set_it() -> None:
    store = Memory()
    run(store, "pause", "--reason", "rolled back a fault")
    code, out, err, reached = run(store, "resume")
    assert (code, err, reached) == (ithildin.DONE, "", ["paper1"])
    assert KEY not in store.blobs
    assert f"lifted the pause on promotion at {KEY}, which a pause stands, set by {WHO}" in out
    promotion.not_paused(store)


def test_a_resume_with_no_pause_does_nothing() -> None:
    code, out, _, _ = run(Memory(), "resume")
    assert code == ithildin.DONE
    assert f"nothing to do: no pause on promotion stands at {KEY}" in out


class Racing(Memory):
    """A store where a second pause replaces the first between the resume's read and delete.

    It lands while the resume reads who set the pause, after the read of its tag, so a resume
    that read the tag again just before its delete would lift the second pause unseen.
    """

    def __init__(self, at: str) -> None:
        super().__init__()
        self.at = at

    def _again(self, key: str) -> None:
        if key in self.blobs:
            self.blobs[key] = b'{"format": 1, "by": "x", "at": "y", "why": "again"}'

    def get(self, key: str) -> bytes:
        if self.at == "get":
            self._again(key)
        return super().get(key)

    def delete_if_match(self, key: str, etag: str) -> None:
        if self.at == "delete":
            self._again(key)
        super().delete_if_match(key, etag)


@pytest.mark.parametrize("at", ["get", "delete"])
def test_a_resume_lifts_only_the_pause_it_read(at: str) -> None:
    store = Racing(at="")
    run(store, "pause", "--reason", "first")
    store.at = at
    code, _, err, _ = run(store, "resume")
    assert code == ithildin.REFUSED and KEY in store.blobs
    assert "was set again" in err and "again only once that has ended" in err


class Unreadable(Memory):
    """A store whose read of the pause's body fails, as S3 does under a policy or an outage."""

    def get(self, key: str) -> bytes:
        raise StoreError(key, "403 AccessDenied")


@pytest.mark.parametrize("store", [Unreadable(), Memory()], ids=["refused", "not-json"])
def test_a_pause_whose_record_cannot_be_read_still_stands_and_still_lifts(store) -> None:
    store.blobs[KEY] = b"not json"
    store._keys = [KEY]
    code, out, _, _ = run(store, "pause", "--reason", "second")
    assert code == ithildin.DONE and store.blobs[KEY] == b"not json"
    assert "nothing to do: a pause stands, whose record cannot be read" in out
    code, out, _, _ = run(store, "resume")
    assert code == ithildin.DONE and KEY not in store.blobs
    assert "which a pause stands, whose record cannot be read" in out


class Answering(Memory):
    """A store whose writes and deletes answer as S3 does under a policy or an outage."""

    def __init__(self, answer: str) -> None:
        super().__init__()
        self.answer = answer

    def create(self, key: str, data: bytes, sha256: str) -> str:
        raise StoreError(key, self.answer)

    def delete_if_match(self, key: str, etag: str) -> None:
        raise StoreError(key, self.answer)


class Unanswered(Memory):
    """A store whose read of the pause's tag fails, as S3 does under a policy or an outage."""

    def __init__(self, answer: str) -> None:
        super().__init__()
        self.answer = answer

    def head(self, key: str):
        raise StoreError(key, self.answer)


@pytest.mark.parametrize(
    ("answer", "code", "said"),
    [
        ("403 AccessDenied", ithildin.REFUSED, "owner's role alone write or delete the pause"),
        ("503 SlowDown", ithildin.UNREACHABLE, "Run the command again once the store answers"),
    ],
)
def test_a_pause_the_store_refuses_or_does_not_answer_says_so(
    answer: str, code: int, said: str
) -> None:
    done, _, err, _ = run(Answering(answer), "pause", "--reason", "why")
    assert done == code and said in err


@pytest.mark.parametrize(
    ("answer", "code", "said"),
    [
        ("403 AccessDenied", ithildin.REFUSED, "so it was not lifted"),
        ("503 SlowDown", ithildin.UNREACHABLE, "may not have been lifted"),
    ],
)
def test_a_resume_the_store_refuses_or_does_not_answer_says_so(
    answer: str, code: int, said: str
) -> None:
    store = Answering(answer)
    store.blobs[KEY] = b'{"format": 1, "by": "a", "at": "b", "why": "c"}'
    store._keys = [KEY]
    done, _, err, _ = run(store, "resume")
    assert done == code and said in err and KEY in store.blobs


@pytest.mark.parametrize(
    ("answer", "code"),
    [("403 AccessDenied", ithildin.REFUSED), ("503 SlowDown", ithildin.UNREACHABLE)],
)
def test_a_resume_that_cannot_read_the_pause_never_says_none_stands(answer: str, code: int) -> None:
    store = Unanswered(answer)
    store.blobs[KEY] = b'{"format": 1, "by": "a", "at": "b", "why": "c"}'
    store._keys = [KEY]
    done, out, err, _ = run(store, "resume")
    assert done == code and KEY in store.blobs
    assert "could not be read" in err and "no pause" not in out


def _section(heading: str, end: str) -> str:
    page = (Path(__file__).parents[1] / "docs" / "what-a-person-runs.md").read_text()
    start = page.index(f"\n{heading}\n")
    return page[start : page.index(end, start + len(heading) + 2)]


@pytest.mark.parametrize(
    ("heading", "end", "pin"),
    [
        ("###### Roll a release back during a session", "\n######", "`ithildin pin set "),
        ("#### Roll paper back", "\n#### ", "Run `ithildin pin set "),
        ("#### Recover from a compromised build", "\n### ", "**Move paper's pin**"),
        ("#### The release's own digest", "\n##### ", "| aws s3 cp --profile ithildin-paper"),
    ],
)
def test_each_procedure_that_moves_paper_s_pin_pauses_first_and_resumes_after(
    heading: str, end: str, pin: str
) -> None:
    """Nothing that stops paper holds a release back, so the pause must stand before the pin."""
    steps = _section(heading, end)
    pause, moved = steps.index("ithildin promotion pause"), steps.index(pin)
    assert pause < moved < steps.rindex("ithildin promotion resume")


def test_a_fix_goes_forward_with_the_switch_pulled_and_the_pause_lifted_once_shadow_holds_it() -> (
    None
):
    """The pause goes only after shadow holds the fix, and the stop only after a session ran it.

    Neither ends another fault's: the pause waits for each, and the pull has a name of its own.
    """
    steps = _section("#### Bring a fix to a stopped paper account", "\n#### ")
    in_order = (
        "**Keep paper stopped.** Pull paper's switch with `ithildin switch pull "
        "--account paper1 --name fix-<issue> ",
        "so each fault has an entry of its own and a clear for one leaves the others",
        "Pull it whatever else stands",
        "take no later step here, and tell the owner at once",
        "Read shadow's pin with",
        "Read both again until that commit is the fix's merge or a later one.",
        "ithildin promotion resume",
        "only once every cause it stands for has ended",
        "**Let the promotion run.**",
        "**Wait for a session to run the fix.**",
        "**Clear the pull**, only then",
        "once a session has run a fix for every rollback its reasons name",
    )
    places = [steps.index(said) for said in in_order]
    assert places == sorted(places)


def test_the_pause_a_person_writes_by_hand_is_the_one_the_job_reads() -> None:
    """A checkout with no pause command writes the record by hand, under the key the job lists."""
    steps = _section("#### Recover from a compromised build", "\n#### ")
    # The write leaves a pause that stands already alone, and sends the file it just wrote.
    body = re.search(r"put-object [^\n]*--body (\S+) --if-none-match '\*'\n", steps)[1]
    assert f"' > {body}\n" in steps
    key, bucket = (
        re.search(rf"put-object [^\n]*--{flag} (\S+)", steps)[1] for flag in ("key", "bucket")
    )
    assert (key, bucket) == (promotion_pause_key(), "ithildin-runtime-paper")
    record = json.loads(re.search(r"printf '%s\\n' '(\{.*\})' > ", steps)[1])
    assert set(record) == {"format", "by", "at", "why"}
    assert record["format"] == pauses.PAUSE_FORMAT


def test_the_halts_page_says_a_pulled_switch_holds_no_release_back() -> None:
    page = (Path(__file__).parents[1] / "docs" / "halts-and-drills.md").read_text()
    row = next(
        line
        for line in page.splitlines()
        if line.startswith("| A strategy file that does not load |")
    )
    assert "The pulled entry holds no release back" in row


def test_the_recovery_starts_papers_vm_only_on_the_pin_step_3_left() -> None:
    """A copied session could write the pin until the revoke, so any change stops the merge."""
    steps = _section("##### Start the new VMs", "\n##### ")
    in_order = (
        "Read paper's pin just before paper's merge",
        "Where it names another digest than step 3 left there, do not merge",
        "Where step 3 found no digest to pick, paper's merge waits",
    )
    places = [steps.index(said) for said in in_order]
    assert places == sorted(places)


def test_the_recovery_with_no_digest_to_pick_says_which_step_lifts_its_pause() -> None:
    """Paper's part of the last steps waits for the pin, which waits for the lift."""
    steps = _section("##### Block every bad digest and move the pins", "\n##### ")
    assert "step 3 there lifts this recovery's pause. Paper's part of steps 8 and 9 waits" in steps


def test_a_pause_is_lifted_only_once_every_cause_it_stands_for_has_ended() -> None:
    """One record stands for several causes, and names the first. So the issues hold the rest."""
    pause = _section("###### `ithildin promotion pause --reason <why>`", "\n###### ")
    resume = _section("###### `ithildin promotion resume`", "\n##### ")
    assert (
        "\n1. Lift a pause only once every cause it stands for has ended. "
        "A fault has ended once its fix is on the digest the next promotion takes, which is the "
        "one shadow's pin names, or that of shadow's newest finished run while paper has a "
        "registered sample open, and a compromised build once its recovery's own steps say to "
        "lift the pause. "
    ) in resume
    # The words each line holds are the words the search looks for, in a closed issue too.
    assert "gh issue list --repo l3a0/ithildin-runtime --state all " in resume
    words = re.search(r"--search '\"([^\"]+)\"'", resume)[1]
    assert f"`{words}`" in pause
    for heading, end in (
        ("###### Roll a release back during a session", "\n######"),
        ("#### Roll paper back", "\n#### "),
        ("##### Stop the broker and every account", "\n##### "),
    ):
        assert f"`{words}`" in _section(heading, end), heading
    for heading, end in (
        ("#### Roll back a bad apply on paper", "\n#### "),
        ("###### Roll a release back during a session", "\n######"),
        ("#### Roll paper back", "\n#### "),
        ("#### Roll shadow back", "\n#### "),
        ("#### When the promotion job refuses or waits", "\n#### "),
        ("##### Stop the broker and every account", "\n##### "),
        ("##### Check the accounts, show the alarms work, and clear", "\n### "),
        ("### Drill a release that fails a Startup check on paper", "\n#### "),
    ):
        assert "first rule" in _section(heading, end), heading
