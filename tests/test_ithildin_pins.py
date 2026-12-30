"""`ithildin pin set` and `pin unblock`, for #355: which release shadow or paper runs next.

Each case runs the tool's `main` against a store in memory, a GitHub that answers from a table
and a person whose typing is scripted, so nothing here reaches AWS or GitHub. A refusal is
judged by the store's bytes, which it must leave as they were.
"""

from __future__ import annotations

import ast
import importlib.util
import io
import json
import re
import subprocess
import sys
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

import ithildinruntime
from ithildinruntime.core import (
    ACCOUNTS,
    BUNDLE_READER,
    EARLIEST,
    LENGTH_READERS,
    READERS,
    SAMPLE_FORMAT,
    START_READERS,
    BlobMissing,
    Conflict,
    SampleEnded,
    SampleOpened,
    StaleTag,
    StoreError,
    StoreUnavailable,
    SupervisorStart,
    blocked_record_key,
    bundle_pin_key,
    checkpoint_key,
    deploy_record_key,
    encode,
    journal_entry_key,
    limits,
    pin_change_key,
    release_pin_key,
    run_stop_key,
    sample_ended_key,
    sample_opened_key,
    sha256_of,
    supervisor_start_key,
)
from ithildinruntime.core.runs import SUPERVISOR_START_FORMAT
from ithildinruntime.journal import Journal, chain, entries
from ithildinruntime.journal.entries import KINDS
from ithildinruntime.runtime import ithildin, promotion
from ithildinruntime.runtime.ithildin.clears import Tools
from ithildinruntime.runtime.ithildin.pins import WORKFLOWS
from ithildinruntime.runtime.ithildin.release_check import GhCli, Refused, Unreachable
from tests.support.journals import BY, Memory, plant_body
from tests.support.starts import format_one

NOW = datetime(2026, 12, 28, 22, 0, 0, 250_000, tzinfo=UTC)
AT = "2026-12-28T22:00:00.250000Z"
LATER = NOW + timedelta(hours=1)
OLD, NEW, OTHER = ("sha256:" + letter * 64 for letter in "abd")
COMMIT = "c" * 40
WHO = "assumed-role/owner/session"
SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
PIN = release_pin_key()
BLOCK = blocked_record_key(OLD)
CHANGE = pin_change_key(NOW)
EVERY = frozenset(
    {
        EARLIEST,
        BUNDLE_READER,
        *READERS.values(),
        *START_READERS.values(),
        *LENGTH_READERS.values(),
    }
)


class Hub:
    """A GitHub whose commit contains the pull requests in `holds`, with `runs` unfinished."""

    def __init__(
        self,
        holds: frozenset[int] = EVERY,
        attests: bool = True,
        runs: Callable[[int], tuple[int, ...]] = lambda asked: (),
    ) -> None:
        self.holds, self.attests, self.runs = holds, attests, runs
        self.asked: list[str] = []
        self.compared: list[int] = []

    def merge_commit(self, pull_request: int) -> str | None:
        return f"{pull_request:040d}"

    def contains(self, commit: str, reader: str) -> bool:
        assert commit == COMMIT
        self.compared.append(int(reader))
        return int(reader) in self.holds

    def attested(self, digest: str, commit: str) -> bool:
        assert (digest, commit) == (NEW, COMMIT)
        return self.attests

    def unfinished(self, workflow: str) -> tuple[int, ...]:
        self.asked.append(workflow)
        return self.runs(len(self.asked))


class Any(Hub):
    """A GitHub that attests every digest."""

    def attested(self, digest: str, commit: str) -> bool:
        return True


def put(store: Memory, key: str, body: object) -> None:
    store.blobs[key] = body if isinstance(body, bytes) else (json.dumps(body) + "\n").encode()
    store._keys = sorted(store.blobs)


def stocked(store: Memory | None = None) -> Memory:
    """Shadow's store, pinned to `OLD`, with a deploy record of both digests and one entry."""
    store = Memory() if store is None else store
    put(store, PIN, {"digest": OLD})
    for digest in (OLD, NEW):
        put(store, deploy_record_key(digest), {"format": 1, "digest": digest, "commit": COMMIT})
    entry(store, "opening")
    return store


def entry(store: Memory, kind: str, name: str = "shadow1") -> None:
    plant_body(Journal(store, name, "f" * 32), {"kind": kind}, NOW)


def run(
    store: Memory,
    *argv: str,
    hub: Hub | None = None,
    typed: str | Callable[[str], str] = "shadow",
    caller=lambda: BY,
    now: datetime = NOW,
):
    out, err = io.StringIO(), io.StringIO()
    made = Tools(store, caller, hub or Hub(), lambda: now)
    ask = typed if callable(typed) else lambda _: typed
    code = ithildin.main(["pin", *argv], tools=lambda _: made, ask=ask, out=out, err=err)
    return code, out.getvalue(), err.getvalue()


def move(store: Memory, digest: str = NEW, environment: str = "shadow", **how):
    given = ("--environment", environment, "--digest", digest, "--reason", "it halts at recover")
    return run(store, "set", *given, **how)


def lift(store: Memory, digest: str = OLD, **how):
    return run(store, "unblock", "--environment", "shadow", "--digest", digest, **how)


def never(_: str) -> str:
    raise AssertionError("it asked before it had checked")


def pinned(store: Memory) -> str:
    return json.loads(store.blobs[PIN])["digest"]


# The line for a pin left on a digest that is blocked.
STUCK = f"While the pin names {OLD} and a block on it stands, the next session refuses to start"


def refused(store: Memory, said: str, **how) -> None:
    """The move is refused for `said` in one line, and the store holds what it held."""
    before = dict(store.blobs)
    code, _, err = move(store, **how)
    assert (code, err.count("\n")) == (ithildin.REFUSED, 1), err
    assert re.search(said, err), err
    assert store.blobs == before


# What a move writes


def test_a_move_blocks_the_digest_it_replaces_moves_the_pin_and_records_the_change() -> None:
    store = stocked()
    code, out, err = move(store)
    assert (code, err) == (ithildin.DONE, "")
    # The pin's bytes are what the deploy and the promotion job write.
    assert store.blobs[PIN] == f'{{"digest": "{NEW}"}}\n'.encode()
    shared = {"format": 1, "at": AT, "by": BY, "why": "it halts at recover"}
    assert json.loads(store.blobs[BLOCK]) == {**shared, "digest": OLD, "replaced_by": NEW}
    change = {**shared, "digest": NEW, "replaced": OLD, "replay_owed": []}
    assert json.loads(store.blobs[CHANGE]) == change
    assert f"shadow's pin will move from {OLD} to {NEW}, built from commit cccccccccccc" in out
    assert f"and {OLD} will be blocked on shadow, because it halts at recover" in out
    assert "shadow1's journal holds 1 entries" in out
    assert f"shadow's pin names {NEW}, and this move left {OLD} blocked on shadow" in out
    assert f"The VM takes {NEW} at the next session. A session under way keeps {OLD}, and" in out
    assert "lost or rebooted before that session ends refuses to start again on it" in out
    assert BY not in out
    # What the command wrote is what the promotion job refuses on.
    with pytest.raises(promotion.Refused):
        promotion.not_blocked(store, OLD, "a bucket")


def test_the_record_is_written_first_then_the_block_and_the_pin_last() -> None:
    written: list[str] = []

    class Ordered(Memory):
        def create(self, key, data, sha256):
            written.append(key)
            return super().create(key, data, sha256)

        def replace_if_match(self, key, data, sha256, etag):
            written.append(key)
            return super().replace_if_match(key, data, sha256, etag)

    store = stocked(Ordered())
    written.clear()
    assert move(store)[0] == ithildin.DONE
    assert written == [CHANGE, BLOCK, PIN]


def test_paper_moves_on_its_promotion_record_and_its_own_workflow_and_journal() -> None:
    store = Memory()
    put(store, PIN, {"digest": OLD})
    assert promotion.promotion_record(store, NEW, COMMIT, "1", NOW)
    store._keys = sorted(store.blobs)
    entry(store, "suite", "paper1")
    hub = Hub()
    code, out, err = move(store, environment="paper", hub=hub, typed="paper")
    assert (code, err, pinned(store)) == (ithildin.DONE, "", NEW)
    assert hub.asked == ["promote.yml", "promote.yml"] and READERS["suite"] in hub.compared
    assert "paper1's journal holds 1 entries" in out


@pytest.mark.parametrize("record", ["open", "half-written", "ended"])
def test_4_a_rollback_during_a_sample_records_the_replay_it_owes(record: str) -> None:
    store = Memory()
    put(store, PIN, {"digest": OLD})
    assert promotion.promotion_record(store, NEW, COMMIT, "1", NOW)
    entry(store, "suite", "paper1")
    opened = SampleOpened(SAMPLE_FORMAT, "paper1", "chan-1", "a" * 64, NOW, BY)
    data = b"{" if record == "half-written" else encode(opened)
    store.create(sample_opened_key("paper1", "chan-1"), data, sha256_of(data))
    if record == "ended":
        end = encode(SampleEnded(SAMPLE_FORMAT, "paper1", "chan-1", "a" * 64, 1, 2, NOW))
        store.create(sample_ended_key("paper1", "chan-1"), end, sha256_of(end))
    code, out, err = move(store, environment="paper", typed="paper")
    # The rollback goes through whatever the sample's record says.
    assert (code, err, pinned(store)) == (ithildin.DONE, "", NEW)
    (change,) = [json.loads(b) for k, b in store.blobs.items() if k.startswith("release/changes/")]
    owed = [one["registration"] for one in change["replay_owed"]]
    assert owed == ([] if record == "ended" else ["chan-1"])
    assert ("owes it a replay" in out) is (record != "ended")


def test_a_rollback_whose_samples_cannot_be_listed_still_records_a_replay_owed() -> None:
    class Unlisting(Memory):
        def list(self, prefix: str, after: str | None = None):
            if "/samples/" in prefix:
                raise StoreUnavailable(prefix, "503 SlowDown")
            return super().list(prefix, after)

    store = Unlisting()
    put(store, PIN, {"digest": OLD})
    assert promotion.promotion_record(store, NEW, COMMIT, "1", NOW)
    entry(store, "suite", "paper1")
    code, out, err = move(store, environment="paper", typed="paper")
    assert (code, err, pinned(store)) == (ithildin.DONE, "", NEW)
    (change,) = [json.loads(b) for k, b in store.blobs.items() if k.startswith("release/changes/")]
    assert [one["registration"] for one in change["replay_owed"]] == [""]


def test_a_move_on_shadow_owes_no_sample_a_replay() -> None:
    # Only paper holds a sample, so shadow's folder of samples is never listed.
    class Refusing(Memory):
        def list(self, prefix: str, after: str | None = None):
            if "/samples/" in prefix:
                raise AssertionError(prefix)
            return super().list(prefix, after)

    store = Refusing()
    store.blobs.update(stocked().blobs)
    assert move(store)[0] == ithildin.DONE
    (change,) = [json.loads(b) for k, b in store.blobs.items() if k.startswith("release/changes/")]
    assert change["replay_owed"] == []


def test_a_rollback_and_its_way_forward_again() -> None:
    store = stocked()
    assert move(store)[0] == ithildin.DONE
    before = dict(store.blobs)
    code, _, err = move(store, OLD, hub=Any())
    assert code == ithildin.REFUSED and store.blobs == before
    assert f"{OLD} is blocked, set by {WHO} at {AT}, because it halts at recover" in err
    assert lift(store)[0] == ithildin.DONE
    assert move(store, OLD, hub=Any(), now=LATER)[0] == ithildin.DONE
    assert pinned(store) == OLD and blocked_record_key(NEW) in store.blobs


# What it refuses, changing nothing


def test_the_commands_reach_shadow_and_paper_alone_through_their_own_buckets() -> None:
    assert set(WORKFLOWS) == {"shadow", "paper"}
    assert set(WORKFLOWS) == {one.environment for one in ACCOUNTS.values()}
    for environment in WORKFLOWS:
        reached: list[str] = []

        def tools(place, reached=reached) -> Tools:
            reached.append(place.environment)
            raise Refused("enough")

        for command in (["set", "--reason", "x"], ["unblock"]):
            given = ["pin", *command, "--environment", environment, "--digest", NEW]
            assert ithildin.main(given, tools=tools, err=io.StringIO()) == ithildin.REFUSED
        assert reached == [environment, environment]
    code, _, err = move(stocked(), environment="live")
    assert code == ithildin.USAGE and "live" in err


@pytest.mark.parametrize("why", ["", "  "])
def test_a_move_needs_a_reason(why: str) -> None:
    store = stocked()
    before = dict(store.blobs)
    given = ("set", "--environment", "shadow", "--digest", NEW, "--reason", why)
    assert run(store, *given)[0] == ithildin.USAGE and store.blobs == before
    assert run(store, *given[:-2])[0] == ithildin.USAGE and store.blobs == before


@pytest.mark.parametrize("digest", ["b" * 64, "sha256:" + "B" * 64, "latest"])
def test_a_value_that_is_no_digest_is_refused(digest: str) -> None:
    refused(stocked(), "is no image digest", digest=digest)
    code, _, err = lift(stocked(), digest)
    assert code == ithildin.REFUSED and "is no image digest" in err


def test_a_digest_with_no_record_is_refused() -> None:
    store = stocked()
    del store.blobs[deploy_record_key(NEW)]
    store._keys = sorted(store.blobs)
    refused(store, "neither a deploy record nor a promotion record")


def test_a_blocked_digest_is_refused() -> None:
    store = stocked()
    put(store, blocked_record_key(NEW), b"{}")
    refused(store, "is blocked, by a record that cannot be read", typed=never)


@pytest.mark.parametrize("read", ["head", "get"])
@pytest.mark.parametrize("digest", [OLD, NEW])
def test_a_block_that_cannot_be_read_is_never_no_block(digest: str, read: str) -> None:
    store = stocked()
    put(store, blocked_record_key(digest), b"{}")
    before = dict(store.blobs)
    reads = getattr(store, read)

    def fails(key: str):
        if key == blocked_record_key(digest):
            raise StoreUnavailable(key, "503 SlowDown")
        return reads(key)

    setattr(store, read, fails)
    for code, _, err in (move(store), lift(store, digest)):
        assert code == ithildin.UNREACHABLE
        assert f"the block at {blocked_record_key(digest)} could not be read" in err
        assert store.blobs == before


def test_a_block_set_while_the_person_types_is_refused() -> None:
    store = stocked()

    def typed(_: str) -> str:
        put(store, blocked_record_key(NEW), b"{}")
        return "shadow"

    code, _, err = move(store, typed=typed)
    assert code == ithildin.REFUSED and "is blocked" in err
    assert pinned(store) == OLD and BLOCK not in store.blobs


def test_an_entry_journaled_while_the_person_types_is_read_before_the_pin_moves() -> None:
    store = stocked()

    def typed(_: str) -> str:
        entry(store, "outside_fill")
        return "shadow"

    code, _, err = move(store, typed=typed, hub=Hub(EVERY - {READERS["outside_fill"]}))
    assert code == ithildin.REFUSED and "journal holds a outside_fill" in err
    assert pinned(store) == OLD and BLOCK not in store.blobs


def test_an_entry_and_its_checkpoint_stored_during_the_read_are_no_lost_entry() -> None:
    class Growing(Memory):
        armed = False

        def list(self, prefix, after):
            found = super().list(prefix, after)
            if self.armed and prefix.startswith("journal") and "checkpoints" not in prefix:
                put(self, checkpoint_key("shadow1", 500), b"{}")
            return found

    store = stocked(Growing())
    store.armed = True
    assert move(store, typed="")[2] == (
        "ithildin: refused: shadow was not typed, so nothing was written\n"
    )


def test_a_digest_whose_attestation_does_not_verify_is_refused() -> None:
    refused(
        stocked(),
        f"gh attestation verify did not pass for {NEW} at commit {COMMIT}",
        hub=Hub(attests=False),
    )


def test_a_digest_before_option_2_is_refused_whatever_the_journal_holds() -> None:
    refused(stocked(), f"#{EARLIEST}, and no environment goes back", hub=Hub(EVERY - {EARLIEST}))


@pytest.mark.parametrize("kind", sorted(KINDS))
def test_a_digest_that_cannot_read_a_kind_the_journal_holds_is_refused(kind: str) -> None:
    store = stocked()
    entry(store, kind)
    said = f"{NEW}, built from commit c{{12}}, does not contain .*#{READERS[kind]}, and shadow1's"
    refused(store, said, hub=Hub(EVERY - {READERS[kind]}))


@pytest.mark.parametrize("held", [{"strategies": "a" * 64}, {"strategies": "none"}, b"{"])
def test_no_release_that_cannot_read_a_bundle_runs_while_the_pin_names_one(held: object) -> None:
    store = stocked()
    put(store, bundle_pin_key(), held)
    before_it = Hub(EVERY - {BUNDLE_READER})
    refused(store, f"#{BUNDLE_READER}, and shadow's strategies' pin names a bundle", hub=before_it)
    # Moving that pin back is no way past it, since the command records what it replaced.
    put(store, bundle_pin_key(), {"strategies": "image"})
    change = {"strategies": "image", "replaced_strategies": "a" * 64}
    put(store, pin_change_key(NOW - timedelta(hours=1)), change)
    refused(store, f"#{BUNDLE_READER}, and .* records that shadow's", hub=before_it)


@pytest.mark.parametrize(
    "change",
    [
        {"strategies": "a" * 64, "replaced_strategies": "image"},
        {"strategies": "image", "replaced_strategies": "a" * 64},
        b"{",
        [],
    ],
)
def test_no_such_release_runs_once_a_session_may_have_run_a_bundle(change: object) -> None:
    """It cannot read the plan of such a session, which a start, a report and a sample may need."""
    store = stocked()
    put(store, bundle_pin_key(), {"strategies": "image"})
    # The image's own first pin, and a move of the image, say nothing about a bundle.
    first = {"digest": OLD, "strategies": "image", "replaced_strategies": None}
    put(store, pin_change_key(NOW - timedelta(days=1)), first)
    put(store, pin_change_key(NOW - timedelta(days=3)), {"digest": OLD, "replaced": NEW})
    key = pin_change_key(NOW - timedelta(days=2))
    put(store, key, change)
    before_it = Hub(EVERY - {BUNDLE_READER})
    refused(store, f"#{BUNDLE_READER}, and {key} records that shadow's", hub=before_it)
    del store.blobs[key]
    store._keys = sorted(store.blobs)
    assert move(store, hub=before_it)[0] == ithildin.DONE


def test_a_reader_no_entry_asks_for_refuses_nothing() -> None:
    hub = Hub(frozenset({EARLIEST, READERS["opening"]}))
    assert move(stocked(), hub=hub)[0] == ithildin.DONE
    assert hub.compared == [READERS["opening"], EARLIEST] * 2


def test_a_reader_that_has_not_merged_is_refused() -> None:
    class Unmerged(Hub):
        def merge_commit(self, pull_request: int) -> str | None:
            return None if pull_request == EARLIEST else super().merge_commit(pull_request)

    refused(stocked(), f"#{EARLIEST} has not merged", hub=Unmerged())


def test_a_kind_this_checkout_does_not_know_is_refused() -> None:
    store = stocked()
    entry(store, "a_newer_kind")
    refused(store, "entry 2 .* is a a_newer_kind, which this checkout does not know")


def test_a_journal_that_does_not_read_clean_is_refused() -> None:
    store = stocked()
    entry(store, "read")
    entry(store, "read")
    del store.blobs[journal_entry_key("shadow1", 2)]
    store._keys = sorted(store.blobs)
    refused(store, "shadow1's journal does not read clean")


def test_a_journal_the_store_cannot_give_whole_moves_nothing() -> None:
    """Entry 2 asks for a reader NEW lacks, so a read cut short there must not pass."""
    store = stocked()
    entry(store, "outside_fill")
    before = dict(store.blobs)
    gets = store.get

    def get(key: str) -> bytes:
        if key == journal_entry_key("shadow1", 2):
            raise StoreUnavailable(key, "503 SlowDown")
        return gets(key)

    store.get = get  # type: ignore[method-assign]
    code, _, err = move(store)
    assert code == ithildin.UNREACHABLE and "shadow1's journal could not be read" in err
    assert store.blobs == before


def test_a_journal_that_lost_its_newest_entry_is_refused(monkeypatch) -> None:
    monkeypatch.setattr(chain, "CHECKPOINT", 1)
    store = stocked()
    put(store, checkpoint_key("shadow1", 1), b"{}")
    assert move(store)[0] == ithildin.DONE
    store = stocked()
    # The newest checkpoint decides, since the older one's entry is still there.
    put(store, checkpoint_key("shadow1", 1), b"{}")
    put(store, checkpoint_key("shadow1", 2), b"{}")
    refused(store, "ends at entry 1, and a checkpoint holds entry 2")


@pytest.mark.parametrize("length", sorted(LENGTH_READERS))
def test_a_journal_longer_than_a_release_can_read_is_refused(length: int, monkeypatch) -> None:
    """The limits are scaled down, since the fold is not read and only the count decides."""
    reader = LENGTH_READERS[length]
    monkeypatch.setattr("ithildinruntime.runtime.ithildin.pins.LENGTH_READERS", {3: reader})
    store = stocked()
    entry(store, "read")
    entry(store, "read")
    kept = dict(store.blobs)
    assert move(store, hub=Hub(EVERY - {reader}))[0] == ithildin.DONE
    longer = Memory(kept)
    entry(longer, "read")
    said = f"#{reader}, and shadow1's journal holds more than 3 entries"
    refused(longer, said, hub=Hub(EVERY - {reader}))


def test_an_open_runs_start_record_asks_for_the_release_that_reads_its_format() -> None:
    reader = START_READERS[2]
    start = SupervisorStart(2, "shadow", "2026-12-28", "boot1", 1, OLD, NOW, "i-1", None)
    key = supervisor_start_key("shadow", "2026-12-28", "boot1", 1)
    store = stocked()
    put(store, key, format_one(replace(start, format=1, instance=None)))
    assert move(store, hub=Hub(EVERY - {reader}))[0] == ithildin.DONE
    store = stocked()
    put(store, key, encode(start))
    refused(store, f"#{reader}, and {key} is of a run still open", hub=Hub(EVERY - {reader}))
    put(store, run_stop_key("shadow", "2026-12-28"), b"{}")
    assert move(store, hub=Hub(EVERY - {reader}))[0] == ithildin.DONE


@pytest.mark.parametrize("asked", [1, 2])
def test_an_unfinished_run_of_the_workflow_that_moves_the_pin_is_refused(asked: int) -> None:
    hub = Hub(runs=lambda count: (71, 70) if count == asked else ())
    refused(stocked(), "publish.yml moves this pin too, .*runs/70, .*runs/71", hub=hub)


@pytest.mark.parametrize("typed", ["", "paper", "Shadow", "y"])
def test_any_word_but_the_environments_name_is_refused(typed: str) -> None:
    refused(stocked(), "shadow was not typed, so nothing was written", typed=typed)


def test_the_person_is_shown_the_move_before_typing_and_nothing_is_written_yet() -> None:
    store = stocked()
    before = dict(store.blobs)
    shown: list[str] = []

    def typed(prompt: str) -> str:
        shown.append(prompt)
        assert store.blobs == before
        return " shadow\n"

    assert move(store, typed=typed)[0] == ithildin.DONE
    assert shown == ["Type shadow to go on: "]


@pytest.mark.parametrize("ending", [EOFError, KeyboardInterrupt])
def test_no_one_at_the_keyboard_or_ctrl_c_types_nothing(ending, monkeypatch) -> None:
    def closed(_: str) -> str:
        raise ending

    monkeypatch.setattr("builtins.input", closed)
    assert ithildin._ask("Type shadow to go on: ") == ""


@pytest.mark.parametrize("pin", [b"{}", b"no json", b'{"digest": "latest"}', b"[]"])
def test_a_pin_that_names_no_digest_is_refused(pin: bytes) -> None:
    store = stocked()
    put(store, PIN, pin)
    refused(store, "names no digest")


def test_a_missing_pin_is_refused() -> None:
    store = stocked()
    del store.blobs[PIN]
    store._keys = sorted(store.blobs)
    refused(store, "no pin is stored")


def test_a_caller_sts_cannot_name_ends_unreached_before_any_write() -> None:
    def unknown() -> str:
        raise RuntimeError("no caller")

    store = stocked()
    before = dict(store.blobs)
    assert move(store, caller=unknown)[0] == ithildin.UNREACHABLE and store.blobs == before


# A write the store refuses, does not answer, or a crash cuts short


class Faulty(Memory):
    """A store whose write of one key fails as told, before or after it lands."""

    def __init__(self, key: str, error: BaseException, lands: bool = False) -> None:
        super().__init__()
        self.key, self.error, self.lands = key, error, lands
        self.armed = False

    def _fail(self, key: str, write: Callable[[], str]) -> str:
        if not self.armed or key != self.key:
            return write()
        self.armed = False
        if self.lands:
            write()
        raise self.error

    def create(self, key, data, sha256):
        return self._fail(key, lambda: super(Faulty, self).create(key, data, sha256))

    def replace_if_match(self, key, data, sha256, etag):
        return self._fail(
            key, lambda: super(Faulty, self).replace_if_match(key, data, sha256, etag)
        )


def faulty(key: str, error: BaseException, lands: bool = False) -> Faulty:
    store = Faulty(key, error, lands)
    stocked(store)
    store.armed = True
    return store


def test_a_pin_write_refused_to_this_login_says_what_stands_and_who_may() -> None:
    store = faulty(PIN, StoreUnavailable(PIN, "403 AccessDenied"))
    code, _, err = move(store)
    assert code == ithildin.REFUSED and pinned(store) == OLD and BLOCK in store.blobs
    assert "the store refused this login (403 AccessDenied). Of the roles a person holds" in err
    assert f"{STUCK} and pages" in err


def test_a_pin_moved_after_it_was_read_is_never_overwritten() -> None:
    store = stocked()

    def typed(_: str) -> str:
        put(store, PIN, {"digest": OTHER})
        return "shadow"

    code, _, err = move(store, typed=typed)
    assert code == ithildin.REFUSED
    assert f"the pin names {OTHER}, not {NEW} (" in err and f"This run left {OLD} blocked" in err
    assert f"Where {OLD} is wanted again, the owner lifts the block" in err
    assert pinned(store) == OTHER and BLOCK in store.blobs


def test_a_pin_moved_between_the_reads_of_its_tag_and_its_bytes_is_never_overwritten() -> None:
    class Racing(Memory):
        def get(self, key: str) -> bytes:
            data = super().get(key)
            if key == PIN and pinned(self) == OLD:
                put(self, PIN, {"digest": OTHER})
            return data

        def head(self, key: str):
            stored = super().head(key)
            if key == PIN and pinned(self) == OLD:
                put(self, PIN, {"digest": OTHER})
            return stored

    store = stocked(Racing())
    move(store)
    assert pinned(store) == OTHER


@pytest.mark.parametrize(
    "error",
    [
        None,
        Conflict(PIN, "409 ConditionalRequestConflict"),
        StoreUnavailable(PIN, "403 AccessDenied"),
        StoreUnavailable(PIN, "no answer"),
    ],
)
def test_two_moves_off_one_digest_leave_it_blocked_whichever_one_wins(error) -> None:
    """The run that loses never deletes the block the run that won rests on."""

    class Raced(Memory):
        second = False

        def replace_if_match(self, key, data, sha256, etag):
            if key == PIN and not self.second:
                self.second = True
                put(self, deploy_record_key(OTHER), {"digest": OTHER, "commit": COMMIT})
                assert move(self, OTHER, hub=Any(), now=LATER)[0] == ithildin.DONE
                if error is not None:
                    raise error
            return super().replace_if_match(key, data, sha256, etag)

    store = stocked(Raced())
    code, _, err = move(store)
    assert code == ithildin.REFUSED and f"the pin names {OTHER}, not {NEW} (" in err
    assert pinned(store) == OTHER
    with pytest.raises(promotion.Refused):
        promotion.not_blocked(store, OLD, "a bucket")


def test_a_pin_deleted_after_it_was_read_is_not_written_back() -> None:
    store = stocked()

    def typed(_: str) -> str:
        del store.blobs[PIN]
        store._keys = sorted(store.blobs)
        return "shadow"

    code, _, err = move(store, typed=typed)
    assert code == ithildin.UNREACHABLE and "reading it back failed too: no pin is stored" in err
    assert STUCK in err
    assert PIN not in store.blobs and BLOCK in store.blobs


@pytest.mark.parametrize("error", [StoreUnavailable(PIN, "no answer"), StaleTag(PIN, "412")])
def test_a_pin_write_that_landed_unseen_goes_on(error: Exception) -> None:
    store = faulty(PIN, error, lands=True)
    code, _, err = move(store)
    assert (code, err, pinned(store)) == (ithildin.DONE, "", NEW)
    assert BLOCK in store.blobs and CHANGE in store.blobs


@pytest.mark.parametrize(
    ("key", "error", "lands"),
    [
        (BLOCK, StoreUnavailable(BLOCK, "no answer"), False),
        (BLOCK, StoreUnavailable(BLOCK, "no answer"), True),
        (PIN, StoreUnavailable(PIN, "no answer"), False),
        (PIN, Conflict(PIN, "409 ConditionalRequestConflict"), False),
        (PIN, StaleTag(PIN, "412"), False),
        (PIN, KeyboardInterrupt(), False),
    ],
)
def test_a_write_that_did_not_land_is_finished_by_a_rerun(
    key: str, error: BaseException, lands: bool
) -> None:
    store = faulty(key, error, lands)
    code, _, err = move(store)
    assert code == ithildin.UNREACHABLE and pinned(store) == OLD and CHANGE in store.blobs
    assert STUCK in err and err.count("\n") == 1
    if key == PIN and isinstance(error, StoreError):
        assert f"the pin may not have moved ({error.answer})" in err
    assert (BLOCK in store.blobs) is (key == PIN or lands)
    code, out, _ = move(store, now=LATER)
    assert code == ithildin.DONE
    assert (f"the pin names {OLD}, which is blocked, set by {WHO}" in out) is (key == PIN or lands)
    assert pinned(store) == NEW and BLOCK in store.blobs and pin_change_key(LATER) in store.blobs


def test_a_pin_that_cannot_be_read_after_its_write_keeps_the_block() -> None:
    """A tag the store refused may be this run's own write resent, so only the pin can say."""
    store = faulty(PIN, StaleTag(PIN, "412"))
    heads = Memory.head

    def head(key: str):
        if key == PIN and not store.armed:
            raise StoreUnavailable(PIN, "503 SlowDown")
        return heads(store, key)

    store.head = head  # type: ignore[method-assign]
    code, _, err = move(store)
    assert code == ithildin.UNREACHABLE and "the pin may not have moved" in err
    assert BLOCK in store.blobs


def test_a_block_the_store_refuses_ends_the_move_before_the_pin() -> None:
    store = faulty(BLOCK, StoreUnavailable(BLOCK, "403 AccessDenied"))
    code, _, err = move(store)
    assert code == ithildin.REFUSED and pinned(store) == OLD and BLOCK not in store.blobs
    assert "no block was written: the store refused this login" in err
    assert "Of the roles a person holds" in err


@pytest.mark.parametrize(
    ("answer", "code"),
    [("403 AccessDenied", ithildin.REFUSED), ("no answer", ithildin.UNREACHABLE)],
)
def test_a_record_that_is_not_confirmed_moves_nothing(answer: str, code: int) -> None:
    store = faulty(CHANGE, StoreUnavailable(CHANGE, answer))
    before = dict(store.blobs)
    given, _, err = move(store)
    assert given == code and "nothing moved, and the record of this try at" in err
    assert ("Of the roles a person holds" in err) is answer.startswith("403")
    assert store.blobs == before
    assert move(store, now=LATER)[0] == ithildin.DONE


def test_ctrl_c_after_the_pin_moved_leaves_nothing_to_finish() -> None:
    store = faulty(PIN, KeyboardInterrupt(), lands=True)
    code, _, err = move(store)
    assert code == ithildin.UNREACHABLE and STUCK in err
    assert {CHANGE, BLOCK} <= set(store.blobs) and pinned(store) == NEW
    before = dict(store.blobs)
    code, out, _ = move(store, typed="nothing is asked", now=LATER)
    assert code == ithildin.DONE and f"nothing to do: the pin names {NEW} already" in out
    assert store.blobs == before


def test_a_refused_rerun_says_first_that_the_pin_names_a_blocked_digest() -> None:
    store = stocked()
    by_hand = {"at": AT, "by": "owner", "why": "compromised build", "replaced_by": "none"}
    put(store, BLOCK, by_hand)
    before = dict(store.blobs)
    code, out, _ = move(store, typed="")
    assert code == ithildin.REFUSED and store.blobs == before
    first = out.splitlines()[0]
    assert first.startswith(f"the pin names {OLD}, which is blocked, set by owner at {AT}, because")
    assert "compromised build" in first and STUCK in first and "unblock" not in first


@pytest.mark.parametrize("block", [b"{}", b"no json", {"replaced_by": "none", "why": "bad"}])
def test_a_standing_block_keeps_its_words_and_the_record_takes_this_moves(block: object) -> None:
    store = stocked()
    put(store, BLOCK, block)
    stood = store.blobs[BLOCK]
    assert move(store)[0] == ithildin.DONE and store.blobs[BLOCK] == stood
    assert json.loads(store.blobs[CHANGE])["why"] == "it halts at recover"


def test_the_next_records_replaced_digest_shows_a_move_that_did_not_land() -> None:
    store = faulty(PIN, StoreUnavailable(PIN, "no answer"))
    put(store, deploy_record_key(OTHER), {"digest": OTHER, "commit": COMMIT})
    assert move(store)[0] == ithildin.UNREACHABLE
    assert move(store, OTHER, hub=Any(), now=LATER)[0] == ithildin.DONE
    changes = [json.loads(store.blobs[key]) for key in (CHANGE, pin_change_key(LATER))]
    assert [(c["replaced"], c["digest"]) for c in changes] == [(OLD, NEW), (OLD, OTHER)]


def test_a_digest_the_pin_names_already_writes_nothing() -> None:
    store = stocked()
    before = dict(store.blobs)
    code, out, _ = move(store, OLD)
    assert code == ithildin.DONE and "nothing to do" in out and store.blobs == before


def test_a_pinned_digest_that_is_blocked_is_no_done_move() -> None:
    store = stocked()
    put(store, BLOCK, b"{}")
    refused(store, "is blocked", digest=OLD)


@pytest.mark.parametrize(
    ("after", "cause"),
    [("slow", "503 SlowDown"), ("deleted", "no pin is stored"), ("empty", "names no digest")],
)
def test_a_pin_that_cannot_be_read_back_is_said_to_have_moved(after: str, cause: str) -> None:
    class Unread(Memory):
        def replace_if_match(self, key, data, sha256, etag):
            tag = super().replace_if_match(key, data, sha256, etag)
            if after == "slow":
                self.head = self.gone  # type: ignore[method-assign]
            elif after == "deleted":
                del self.blobs[PIN]
            else:
                put(self, PIN, {})
            return tag

        def gone(self, key: str):
            raise StoreUnavailable(key, "503 SlowDown")

    store = stocked(Unread())
    code, _, err = move(store)
    assert code == ithildin.UNREACHABLE and BLOCK in store.blobs
    assert after != "slow" or pinned(store) == NEW
    said = f"the pin moved to {NEW} and this move left {OLD} blocked, but reading the pin back"
    assert said in err and cause in err.split("back failed: ")[1]


@pytest.mark.parametrize("other", [OTHER, OLD])
def test_a_pin_written_over_just_after_the_move_is_said(other: str) -> None:
    class Overwritten(Memory):
        def replace_if_match(self, key, data, sha256, etag):
            tag = super().replace_if_match(key, data, sha256, etag)
            put(self, PIN, {"digest": other})
            return tag

    store = stocked(Overwritten())
    code, _, err = move(store)
    assert code == ithildin.REFUSED
    assert f"the pin moved to {NEW}, and another writer has since moved it to {other}" in err
    assert f"This move left {OLD} blocked" in err
    assert (STUCK in err) is (other == OLD)
    assert BLOCK in store.blobs


# The unblock


def test_an_unblock_lifts_the_block_and_says_who_set_it() -> None:
    store = stocked()
    move(store)
    code, out, err = lift(store)
    assert (code, err) == (ithildin.DONE, "") and BLOCK not in store.blobs
    assert f"lifted the block on {OLD} on shadow, set by {WHO} at {AT}, because it halts" in out
    assert "This command moves no pin, so read what the pin names now" in out
    assert pinned(store) == NEW and CHANGE in store.blobs


@pytest.mark.parametrize("record", [b"no json", b"[]", b"{}", b'{"by": "x", "why": "y"}'])
def test_an_unblock_lifts_a_record_it_cannot_read(record: bytes) -> None:
    store = stocked()
    put(store, BLOCK, record)
    code, out, _ = lift(store)
    assert code == ithildin.DONE and "by a record that cannot be read" in out
    assert BLOCK not in store.blobs


def test_an_unblock_with_no_block_does_nothing() -> None:
    store = stocked()
    before = dict(store.blobs)
    code, out, _ = lift(store)
    assert code == ithildin.DONE and store.blobs == before
    assert f"nothing to do: {OLD} is not blocked on shadow. Check the digest" in out


@pytest.mark.parametrize(
    ("error", "code", "said"),
    [
        (StaleTag(BLOCK, "412"), ithildin.REFUSED, f"at {BLOCK} was written again"),
        (BlobMissing(BLOCK, "404"), ithildin.DONE, f"the block at {BLOCK} is gone already"),
        (StoreUnavailable(BLOCK, "403 AccessDenied"), ithildin.REFUSED, "owner's role alone may"),
        (
            StoreUnavailable(BLOCK, "no answer"),
            ithildin.UNREACHABLE,
            f"at {BLOCK} may not have been lifted",
        ),
    ],
)
def test_an_unblock_the_store_does_not_carry_out_says_what_stands(
    error: Exception, code: int, said: str
) -> None:
    store = stocked()
    put(store, BLOCK, b"{}")

    def failing(key: str, etag: str) -> None:
        raise error

    store.delete_if_match = failing  # type: ignore[method-assign]
    given, out, err = lift(store)
    assert given == code and said in out + err and "lifted the block" not in out


def test_an_unblock_deletes_only_the_block_it_read() -> None:
    class Racing(Memory):
        def get(self, key: str) -> bytes:
            if key == BLOCK:
                self.blobs[BLOCK] = b'{"why": "again"}'
            return super().get(key)

    store = stocked(Racing())
    put(store, BLOCK, b"{}")
    assert lift(store)[0] == ithildin.REFUSED and BLOCK in store.blobs


# What gh is asked


def answering(answer: object, code: int = 0) -> tuple[GhCli, list[list[str]]]:
    asked: list[list[str]] = []

    def gh(command, **_):
        asked.append(command)
        return subprocess.CompletedProcess(command, code, json.dumps(answer), "")

    return GhCli(run=gh), asked


def test_gh_verifies_the_attestation_the_deploy_asks_for() -> None:
    hub, asked = answering({})
    assert hub.attested(NEW, COMMIT) is True
    repo = "l3a0/ithildin-runtime"
    assert asked == [
        ["gh", "attestation", "verify", f"oci://ghcr.io/{repo}@{NEW}", "--repo", repo]
        + ["--signer-workflow", f"{repo}/.github/workflows/sign.yml"]
        + ["--source-ref", "refs/heads/main", "--source-digest", COMMIT]
    ]
    for failed in (1, -9):
        assert answering({}, failed)[0].attested(NEW, COMMIT) is False


@pytest.mark.parametrize(
    ("script", "kind"), [("deploy_shadow", "Deploy"), ("promote_paper", "Promote")]
)
def test_the_deploy_and_the_promotion_verify_with_the_same_command(
    script: str, kind: str, monkeypatch
) -> None:
    monkeypatch.syspath_prepend(str(SCRIPTS))
    hub, ours = answering({})
    hub.attested(NEW, COMMIT)
    theirs: list[list[str]] = []

    def go(command, **_):
        theirs.append(command)
        return subprocess.CompletedProcess(command, 0, "", "")

    job = SimpleNamespace(run=go, repo="l3a0/ithildin-runtime", digest=NEW, commit=COMMIT)
    getattr(_script(script), kind).attested(job)
    assert ours == theirs


def _script(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(f"pins_{name}", SCRIPTS / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_gh_lists_every_run_that_has_not_completed() -> None:
    states = ["completed", "queued", "in_progress", "waiting", "pending", "requested"]
    hub, asked = answering(
        {"workflow_runs": [{"id": n, "status": one} for n, one in enumerate(states)]}
    )
    assert hub.unfinished("publish.yml") == (1, 2, 3, 4, 5)
    path = "repos/l3a0/ithildin-runtime/actions/workflows/publish.yml/runs?per_page=100"
    assert asked == [["gh", "api", path]]
    assert answering({"workflow_runs": [{"id": 7}]})[0].unfinished("publish.yml") == (7,)


@pytest.mark.parametrize(
    "answer",
    [{}]
    + [{"workflow_runs": runs} for runs in ([], [1], [{}], [{"id": 1, "status": "completed"}, {}])],
)
def test_a_run_list_that_cannot_be_read_is_no_idle_workflow(answer: object) -> None:
    with pytest.raises(Unreachable):
        answering(answer)[0].unfinished("publish.yml")


# The table


def test_every_kind_of_the_journal_names_its_first_reader() -> None:
    """A kind with no row would let a pin go back to a release that cannot read it."""
    assert set(READERS) == set(KINDS)


def test_the_readers_that_decide_a_pin_back_past_option_2_are_these() -> None:
    """Written out here, since every other test takes its number from the table it checks.

    A kind added after these is read first by a later release, so its row names that release's
    pull request and never one of the earliest group. That group's count only falls, when a later
    release widens what a kind may hold and its row moves.
    """
    assert EARLIEST == 737
    assert dict(START_READERS) == {2: 754}
    assert dict(LENGTH_READERS) == {2000: 845, 5000: 868}
    rows: dict[int, set[str]] = {}
    for kind, reader in READERS.items():
        rows.setdefault(reader, set()).add(kind)
    assert len(rows.pop(345)) == 25
    assert rows == {
        336: {"row_cancel", "row_cancel_answer"},
        363: {
            "stop_cleared",
            "clear",
            "switch_pull",
            "switch_clear",
            "strategy_off",
            "strategy_on",
        },
        366: {"cancel"},
        538: {"switch_pull_named", "switch_clear_named"},
        544: {"suite", "suite_end"},
        667: {"breaker_release"},
        876: {"outside_fill"},
        881: {"lost"},
        896: {"disputed_fill"},
        921: {"close"},
        936: {"sample_opened", "sample_ended"},
    }


def test_a_closed_list_that_grows_asks_whether_a_rollback_can_read_it() -> None:
    """An older release halts on a word past the end of a list it closes, or a cap it lacks.

    A word added to one of `journal.entries`' lists moves its kind's row in `core.readers` to the
    pull request that adds it, as `lost` moved. A cap added needs a row in the runbook's table of
    what no rollback may go past, because `pin set` does not read an account's caps.
    """
    assert entries.BREAKERS == ("broker", "store")
    assert entries.SOURCES == ("broker", "other")
    assert entries.ROW_OUTCOMES == ("settled", "refused", "open")
    assert {one.value for one in entries.EXPLAINING} == {"fee", "interest", "dividend"}
    assert limits._FIELDS == {
        *("loss_stop", "max_gross", "max_open_orders", "max_order_qty", "max_position"),
        *("moc_cutoff", "share", "share_step", "stress_high", "stress_low"),
        *("stress_max_age_days", "stress_move", "stress_through", "stress_vintage"),
    }


def test_every_start_format_past_the_first_names_its_first_reader() -> None:
    assert set(START_READERS) == set(range(2, SUPERVISOR_START_FORMAT + 1))


# Each stored format, at the value every release from `EARLIEST` on reads, apart from the two that
# moved since. `SUPERVISOR_START_FORMAT` has its row in `START_READERS`. `HEARTBEAT_FORMAT` moved
# to 2 in #781, and monitoring reads only a heartbeat of the last minutes, so none from before the
# session that starts on the pinned release, and skips one it cannot read. No worker reads a record
# `runtime/held_out_load.py` writes, so a rollback of an account meets none.
FORMATS = {
    "alpha/stage.py _FORMAT": 1,
    "core/alarms.py ALARM_FORMAT": 1,
    # No release before the bundle reads one, and a form a release lacks refuses it whole.
    "core/bundle.py BUNDLE_FORMAT": 1,
    "core/clock.py CLOCK_FORMAT": 3,
    "core/drills.py DRILL_RECORD_FORMAT": 1,
    # Only the owner's tool reads a drill's record, from a checkout of `main`.
    "core/drills.py BUNDLE_DRILL_RECORD_FORMAT": 2,
    "core/drills.py MOVE_DRILL_FORMAT": 1,
    "core/limits.py _FORMAT": 1,
    "core/names.py RECOVER_SETTINGS_FORMAT": 3,
    # `core.readers.BUNDLE_READER` keeps an environment that has run a bundle past its first reader.
    "core/plan.py BUNDLE_PLAN_FORMAT": 3,
    "core/plan.py PLAN_FORMAT": 2,
    "core/records.py HEARTBEAT_FORMAT": 2,
    # A registration ships in the image, so each release reads the files it holds itself.
    "core/registration.py REGISTRATION_FORMAT": 1,
    "core/samples.py SAMPLE_FORMAT": 1,
    # An older release keeps this text as it stands and reads none of it.
    "core/retiring.py RETIRING_FORMAT": 1,
    "core/runs.py RUN_RECORD_FORMAT": 1,
    "core/runs.py SUPERVISOR_START_FORMAT": 2,
    "core/stages.py _CLAIM_FORMAT": 1,
    "core/switch.py SWITCH_FORMAT": 1,
    "core/release_replays.py RELEASE_REPLAY_FORMAT": 1,
    "cost/stage.py _FORMAT": 1,
    "data/stage.py _FORMAT": 5,
    "execution/brokers/faults.py DRILL_FORMAT": 4,
    "execution/brokers/log.py SIM_FORMAT": 1,
    "execution/close.py _FORMAT": 2,
    "execution/holds.py HOLD_FORMAT": 1,
    "execution/lease.py FORMAT": 1,
    "execution/outside.py _FORMAT": 1,
    "execution/runner.py CLAIM_FORMAT": 1,
    "execution/send.py _FORMAT": 3,
    "execution/start.py FORMAT": 1,
    "execution/switch.py FORMAT": 1,
    "execution/sync_thread.py FORMAT": 1,
    "journal/chain.py JOURNAL_FORMAT": 1,
    "monitoring/entries.py _FORMAT": 1,
    "monitoring/pages.py PAGE_FORMAT": 1,
    "monitoring/ping.py _FORMAT": 1,
    "monitoring/replay.py _FORMAT": 1,
    "monitoring/report.py _FORMAT": 2,
    "monitoring/stage.py _FORMAT": 1,
    "portfolio/stage.py _FORMAT": 1,
    "risk/stage.py _FORMAT": 1,
    "runtime/held_out_load.py FORMAT": 1,
    "runtime/ithildin/bundles.py CHANGE_FORMAT": 1,
    "runtime/ithildin/pauses.py PAUSE_FORMAT": 1,
    "runtime/ithildin/pins.py BLOCK_FORMAT": 1,
    "runtime/ithildin/pins.py CHANGE_FORMAT": 1,
    "runtime/loop/receive.py _RESULT_FORMAT": 1,
    "runtime/sealed_rows.py SEALED_FORMAT": 1,
}


def _formats() -> dict[str, int]:
    """Each whole number an `_FORMAT` constant of the package names, by its file and name."""
    root = Path(ithildinruntime.__file__).parent
    found = {}
    for path in sorted(root.rglob("*.py")):
        for node in ast.parse(path.read_text()).body:
            if not isinstance(node, ast.Assign) or not isinstance(node.value, ast.Constant):
                continue
            for target in node.targets:
                if isinstance(target, ast.Name) and re.fullmatch(r"[A-Z_]*FORMAT", target.id):
                    found[f"{path.relative_to(root).as_posix()} {target.id}"] = node.value.value
    return found


def test_a_stored_format_that_moves_asks_whether_a_rollback_can_read_it() -> None:
    """A format past the value here needs a row in `core.readers` where an older release reads it.

    Move the number once the row is there, or once the pull request says why no release before it
    reads such a blob.
    """
    assert _formats() == FORMATS


def test_the_workflows_named_are_the_ones_that_write_each_pin() -> None:
    root = Path(__file__).resolve().parents[1]
    for environment, script in (("shadow", "deploy_shadow.py"), ("paper", "promote_paper.py")):
        assert script in (root / ".github/workflows" / WORKFLOWS[environment]).read_text()
