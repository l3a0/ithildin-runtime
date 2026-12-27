"""What paper's promotion job reads and writes: shadow's comparisons, paper's pin, the record.

docs/architecture/07-deployment.md's environment rule 1 says shadow's release promotes to
paper, whether or not paper has a registered sample open, and environment rule 2 says what
holds one back. `scripts/promote_paper.py` runs the job's steps in order, and this module holds
each step that reads or writes a bucket, so the tests drive them over a folder store.

1. **Which digest a run judges.** The digest shadow's pin names, which `shadow_digest`
   reads, so paper takes shadow's newest deploy. One digest a run, so a night the schedule
   drops never lets a later run promote an older digest over a newer one paper already runs.
2. **Whether paper has taken it.** Paper's pin never moves to a digest shadow deployed
   before the one the pin names, by shadow's deploy records. So the run ends where the pin
   names the digest and paper holds its record, or names a digest deployed later or at the
   same instant, as a shadow rolled back by hand leaves. `taken` says why.
3. **Whether a comparison differs.** `differences` holds the digest where a finished session
   on it, since shadow's deploy record of it, has a decision that no stored comparison
   matched, or a run with no stop stored one that does not match. A session still running that
   has stored no comparison holds nothing, and neither does a shadow with no session on it.
4. **Whether a block names it**, in shadow's bucket or paper's, and **whether a pause on
   promotion stands** in paper's. A block covers one digest, while a pause refuses every
   digest until a person resumes promotion, so a rollback's fault that the next merge carries
   again is not promoted. `not_paused` lists the pause's one key, because the promotion role
   already lists the bucket, and refuses with `Reason.PAUSED`, so the page says a person's
   pause stands. A block or pause read that fails refuses, rather than reading as neither.
5. **The promotion record**, created only where none exists, naming each registered sample the
   release owes a replay. A re-run finds its own, reads it back, and goes on where it names the
   same digest and the replays this run owes.

A digest that waits is `NotYet`, which pages nothing, because what it waits for pages itself.
Every other refusal is `Refused` with a `Reason`, which the job reports as its metric's
dimension, so the page's first line names it.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, date, datetime
from enum import StrEnum

from ithildinruntime.core import (
    REPLAY_OUTPUT,
    REPLAY_STAGE,
    BlobMissing,
    BlobStore,
    CodecError,
    DecisionResult,
    KeyExists,
    Plan,
    RunStop,
    StoreError,
    blocked_record_key,
    decode,
    decode_output,
    deploy_record_key,
    output_key,
    plan_key,
    promotion_pause_key,
    promotion_record_key,
    release_pin_key,
    result_key,
    run_stop_key,
    sha256_of,
)
from ithildinruntime.monitoring.replay import Compared, ReplayResult

__all__ = [
    "NotYet",
    "Reason",
    "Refused",
    "deploy_commit",
    "differences",
    "not_blocked",
    "not_paused",
    "promotion_record",
    "shadow_digest",
    "taken",
]

_MATCHES = (Compared.MATCHED, Compared.EXPLAINED)
# A digest as a pin names it, which every key built from one requires too.
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


class Reason(StrEnum):
    """Why a promotion was refused, which the job reports as its metric's dimension."""

    BLOCKED = "blocked"
    # A person paused promotion, such as before a rollback, until they resume it.
    PAUSED = "promotion-paused"
    READ_FAILED = "read-failed"
    # An attestation refused, a deploy record missing, naming another digest, or naming no
    # time or no commit, an apply that did not pass, a pin naming no digest, shadow's pin
    # missing, a shadow session whose plan and stop disagree, a promotion record naming another
    # digest or leaving out a replay owed, a record or pin write that failed, or a step that
    # raised.
    CHECK_FAILED = "check-failed"


class Refused(Exception):
    """A step that refused the promotion, with its reason and why in words that name no account."""

    def __init__(self, reason: Reason, why: str) -> None:
        super().__init__(why)
        self.reason = reason
        self.why = why


class NotYet(Exception):
    """A digest that waits, and pages nothing, because what it waits for pages on its own."""

    def __init__(self, why: str) -> None:
        super().__init__(why)
        self.why = why


def _read(store: BlobStore, key: str, what: str) -> bytes | None:
    try:
        return store.get(key)
    except BlobMissing:
        return None
    except StoreError as error:
        raise Refused(Reason.READ_FAILED, f"{what} could not be read: {error.answer}") from None


def _decoded[T](store: BlobStore, key: str, kind: type[T], what: str) -> T | None:
    data = _read(store, key, what)
    if data is None:
        return None
    try:
        return decode(data, kind)
    except CodecError:
        raise Refused(Reason.READ_FAILED, f"{what} is not one this checkout reads") from None


def _listed(store: BlobStore, prefix: str, after: str | None, what: str) -> list[str]:
    try:
        return list(store.list(prefix, after))
    except StoreError as error:
        raise Refused(Reason.READ_FAILED, f"{what} could not be listed: {error.answer}") from None


def _is_day(run: str) -> bool:
    try:
        return date.fromisoformat(run).isoformat() == run
    except ValueError:
        return False


def shadow_digest(shadow: BlobStore) -> str:
    """The digest shadow's pin names, which is the newest one shadow deployed.

    Only the deploy job and a rollback write shadow's pin, and the deploy job writes it after
    the digest's deploy record, so step 4 finds that record for every digest this returns.
    A shadow rolled back by hand names an earlier digest, which step 2 never moves paper back
    to. A pin that is missing or names no digest refuses, because missing input means stop.
    """
    pin = _read(shadow, release_pin_key(), "shadow's pin")
    if pin is None:
        raise Refused(Reason.CHECK_FAILED, "shadow holds no pin")
    digest = _field(pin, "digest")
    if not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
        raise Refused(Reason.CHECK_FAILED, "shadow's pin names no digest")
    return digest


def taken(paper: BlobStore, shadow: BlobStore, digest: str) -> str | None:
    """Why the run ends with nothing written, or None where it goes on.

    Paper's pin never moves to a digest shadow deployed before the one the pin names. So the
    run ends where the pin names the digest and paper holds its promotion record, or where the
    pin names a digest shadow deployed after this one or at the same instant, as a shadow
    rolled back by hand leaves.
    It goes on where paper has no pin, or where the pin names a digest shadow deployed before
    this one, which a new promotion and a pin write that failed after its record both leave.
    It also goes on, and writes the record, where the pin names the digest and paper holds no
    promotion record, which only a pin written by hand leaves.
    Shadow's deploy records give each digest's time, and every digest paper takes has one.
    It refuses under `check-failed` where paper's promotion record of the digest names
    another digest, where the pin names no digest, or where the pin names another digest and
    shadow's deploy record of either one is missing, names another digest or names no time.
    """
    record = _read(paper, promotion_record_key(digest), "paper's promotion record")
    if record is not None and _field(record, "digest") != digest:
        raise Refused(Reason.CHECK_FAILED, "paper's promotion record names another digest")
    pin = _read(paper, release_pin_key(), "paper's pin")
    if pin is None:
        return None
    pinned = _field(pin, "digest")
    if pinned == digest:
        return None if record is None else "Paper's pin already names the digest"
    if not isinstance(pinned, str):
        raise Refused(Reason.CHECK_FAILED, "paper's pin names no digest")
    if _deployed_at(shadow, pinned, "paper's pinned digest") >= _deployed_at(
        shadow, digest, "the digest"
    ):
        return (
            "Paper's pin names a digest shadow deployed after this one or at the same instant, "
            "so paper keeps it"
        )
    return None


def _deployed_at(shadow: BlobStore, digest: str, which: str) -> datetime:
    """When shadow's deploy record says it deployed the digest."""
    try:
        data = _read(shadow, deploy_record_key(digest), f"shadow's deploy record of {which}")
    except ValueError:
        raise Refused(Reason.CHECK_FAILED, "paper's pin names no digest") from None
    if data is None:
        raise Refused(Reason.CHECK_FAILED, f"shadow holds no deploy record of {which}")
    at = _field(data, "at")
    try:
        when = datetime.fromisoformat(at) if isinstance(at, str) else None
    except ValueError:
        when = None
    if _field(data, "digest") != digest:
        raise Refused(
            Reason.CHECK_FAILED, f"shadow's deploy record of {which} names another digest"
        )
    if when is None or when.tzinfo is None:
        raise Refused(Reason.CHECK_FAILED, f"shadow's deploy record of {which} names no time")
    return when


def _field(data: bytes, name: str) -> object:
    try:
        body = json.loads(data)
    except ValueError:
        return None
    return body.get(name) if isinstance(body, dict) else None


def differences(shadow: BlobStore, deployments: Iterable[str], digest: str) -> None:
    """Hold `digest` where any comparison shadow stored on it does not match a decision.

    It waits for no session. It reads every run since shadow's deploy record of the digest,
    whether the run stopped, halted, or ended with no record, so a difference holds the digest
    for as long as shadow keeps it. For each run whose plan names the digest and holds a
    decision:

    1. Where a comparison with a replay is stored, it must name the digest and record every
       decision of the plan, each entry for it, as `matched` or `explained`.
    2. Where none is stored, or its result halted, a run that stopped holds the digest, since
       a finished session always stores one. A run with no stop, still running, halted or
       lost, holds nothing, since its halt or its silence pages on its own.

    A comparison that names a decision its plan does not, and a run that stored a decision and
    no plan, refuse, since the supervisor never leaves either. A hold is `NotYet`, which pages
    nothing, because the comparison pages each difference,
    each decision it did not compare, and its own halt. A plan and a stop that name different
    releases refuse under `check-failed`, which pages, because the supervisor writes the stop
    from the plan.
    """
    since = _deployed_at(shadow, digest, "the digest").date()
    for deployment in deployments:
        for run, held in _runs_since(shadow, deployment, since).items():
            where = f"{deployment}'s session {run}"
            plan = _decoded(shadow, plan_key(deployment, run), Plan, f"{where}'s plan")
            stop = _decoded(shadow, run_stop_key(deployment, run), RunStop, f"run {run}'s stop")
            if stop is None and "stop.json" in held:
                raise Refused(Reason.READ_FAILED, f"run {run}'s stop record was listed and is gone")
            if plan is None:
                if stop is not None and stop.release == digest:
                    raise Refused(Reason.READ_FAILED, f"{where} has a stop record and no plan")
                if any(_DECISION.fullmatch(name) for name in held):
                    raise Refused(Reason.READ_FAILED, f"{where} stored a decision and no plan")
                continue
            if stop is not None and stop.release != plan.release:
                raise Refused(
                    Reason.CHECK_FAILED, f"{where}'s plan names another release than its stop"
                )
            if plan.release != digest or not plan.decisions:
                continue
            if stop is None and not _stored(shadow, deployment, run, plan):
                continue
            replay = _replay(shadow, deployment, run, plan)
            if replay.release != digest:
                raise NotYet(f"{where}'s comparison names another release")
            ends: dict[datetime, list[Compared]] = {}
            for d in replay.decisions:
                ends.setdefault(d.decision_at, []).append(d.end)
            times = [d.at for d in plan.decisions]
            if set(ends) - set(times):
                raise Refused(
                    Reason.CHECK_FAILED, f"{where}'s comparison names a decision its plan does not"
                )
            unmatched = [
                at for at in times if not ends.get(at) or any(e not in _MATCHES for e in ends[at])
            ]
            if unmatched:
                raise NotYet(
                    f"{where}'s comparison with a replay does not match {len(unmatched)} of "
                    f"{len(times)} decisions, so the digest is held until a later one"
                )


_DECISION = re.compile(r"\d{8}T\d{6}Z")


def _runs_since(shadow: BlobStore, deployment: str, since: date) -> dict[str, set[str]]:
    """Each run from `since` on that stored anything, in order, with the names its folder holds."""
    prefix = f"runs/{deployment}/"
    runs: dict[str, set[str]] = {}
    for key in _listed(
        shadow, prefix, f"{prefix}{since.isoformat()}", f"shadow's runs of {deployment}"
    ):
        run, _, rest = key.removeprefix(prefix).partition("/")
        if _is_day(run) and run >= since.isoformat():
            runs.setdefault(run, set()).add(rest.partition("/")[0])
    return dict(sorted(runs.items()))


def _stored(shadow: BlobStore, deployment: str, run: str, plan: Plan) -> bool:
    """Whether the session stored a comparison result at its last decision with no halt."""
    last = max(d.at for d in plan.decisions)
    result = _decoded(
        shadow, result_key(deployment, run, last, REPLAY_STAGE), DecisionResult,
        f"{deployment}'s session {run}'s comparison result",
    )  # fmt: skip
    return result is not None and result.halt is None


def _replay(shadow: BlobStore, deployment: str, run: str, plan: Plan) -> ReplayResult:
    """The session's comparison, found through the result of its plan's last decision.

    Where no comparison result is stored, it halted, or it lists no readable comparison, this
    waits with `NotYet`.
    """
    where = f"{deployment}'s session {run}"
    last = max(d.at for d in plan.decisions)
    result = _decoded(
        shadow, result_key(deployment, run, last, REPLAY_STAGE), DecisionResult,
        f"{where}'s comparison result",
    )  # fmt: skip
    if result is None or result.halt is not None:
        raise NotYet(f"{where} stored no comparison with a replay")
    want = output_key(deployment, run, last, REPLAY_STAGE, REPLAY_OUTPUT)
    refs = [ref for ref in result.outputs if ref.key == want]
    if len(refs) != 1:
        raise NotYet(f"{where}'s comparison result lists no comparison")
    data = _read(shadow, want, f"{where}'s comparison")
    if data is None or sha256_of(data) != refs[0].sha256:
        raise NotYet(f"{where}'s comparison is missing or holds other bytes than its result names")
    try:
        file = decode_output(data, ReplayResult)
    except CodecError:
        raise NotYet(f"{where}'s comparison is not one this checkout reads") from None
    if len(file.entries) != 1:
        raise NotYet(f"{where}'s comparison holds {len(file.entries)} entries, not one")
    return file.entries[0]


def deploy_commit(shadow: BlobStore, digest: str) -> str:
    """The commit shadow's deploy record names, which the attestation is checked against."""
    data = _read(shadow, deploy_record_key(digest), "shadow's deploy record")
    if data is None:
        raise Refused(Reason.CHECK_FAILED, "shadow holds no deploy record for the digest")
    commit = _field(data, "commit")
    if _field(data, "digest") != digest or not isinstance(commit, str):
        raise Refused(
            Reason.CHECK_FAILED, "shadow's deploy record names another digest or no commit"
        )
    return commit


def not_blocked(store: BlobStore, digest: str, bucket: str) -> None:
    """Refuse a digest a rollback blocked in `bucket`, or whose block record cannot be read."""
    try:
        store.head(blocked_record_key(digest))
    except BlobMissing:
        return
    except StoreError as error:
        raise Refused(
            Reason.READ_FAILED, f"{bucket}'s block record could not be read: {error.answer}"
        ) from None
    raise Refused(Reason.BLOCKED, f"a rollback blocked the digest in {bucket}'s bucket")


def not_paused(paper: BlobStore) -> None:
    """Refuse every promotion while a pause stands in paper's bucket, or its listing fails.

    It lists the pause's own key as a prefix rather than reading it, because the promotion
    role lists the bucket already and holds no read of the key. A key that only starts with
    the pause's name is no pause.
    """
    key = promotion_pause_key()
    if key in _listed(paper, key, None, "paper's pause on promotion"):
        raise Refused(
            Reason.PAUSED,
            "a person paused promotion to paper, and the pause stands until "
            "`ithildin promotion resume` lifts it",
        )


def promotion_record(
    paper: BlobStore,
    digest: str,
    commit: str,
    run: str,
    now: datetime,
    owed: Sequence[Mapping[str, str]] = (),
) -> bool:
    """Create the promotion record, or read back an earlier run's. True where it is new.

    `owed` names each open sample the release owes a replay, as `runtime.sample.replays_owed`
    gives it, and the sample's verdict waits for a replay of the release over its sessions. A
    record kept from before that leaves one out refuses, because the record is never rewritten
    and the verdict would wait for no replay.
    """
    record = {
        "format": 1,
        "digest": digest,
        "commit": commit,
        "replay_owed": [dict(one) for one in owed],
        "run": run,
        "at": now.astimezone(UTC).isoformat().replace("+00:00", "Z"),
    }
    data = (json.dumps(record, sort_keys=True) + "\n").encode()
    key = promotion_record_key(digest)
    try:
        paper.create(key, data, sha256_of(data))
        return True
    except KeyExists:
        pass
    except StoreError as error:
        raise Refused(
            Reason.CHECK_FAILED, f"the promotion record could not be created: {error.answer}"
        ) from None
    kept = _read(paper, key, "the promotion record a run before created")
    if kept is None:
        raise Refused(Reason.CHECK_FAILED, "the promotion record a run before created is gone")
    if _field(kept, "digest") != digest:
        raise Refused(
            Reason.CHECK_FAILED, "the promotion record kept for the digest names another digest"
        )
    held = _field(kept, "replay_owed")
    names = {
        one.get("registration")
        for one in (held if isinstance(held, list) else [])
        if isinstance(one, dict)
    }
    if {one["registration"] for one in owed} - names:
        raise Refused(
            Reason.CHECK_FAILED,
            "the digest's promotion record is an earlier run's and does not hold the replay this "
            "one owes the open sample. "
            "Give paper the digest with `ithildin pin set`, which records the replay",
        )
    return False
