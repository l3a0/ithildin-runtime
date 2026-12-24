"""The session account check and the pull of the kill switch an outside order or fill owes (#659).

The first half holds `execution/account_check.py`: each of the six differences
its docstring lists halts, a read that matches every pin passes, and what a
person reads names a setting or an entry's id and never a value. The second
half holds `execution/outside_pull.py`: each unmatched order or fill pulls the
kill switch once, creating it and never writing over one, and journals the
pull under the login STS names.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import pytest

from ithildinruntime.core import (
    ACCOUNT_SECTION,
    CLOSE_STAGE,
    RECOVER_SETTINGS_FORMAT,
    SETTINGS_OUTPUT,
    AccountSettings,
    BrokerUnavailable,
    FillsRead,
    Halt,
    HardCaps,
    Outage,
    StoreError,
    StoreUnavailable,
    SwitchEntry,
    SwitchPull,
    body_bytes,
    caps_key,
    decode_output,
    kill_switch_key,
    parse_account_pins,
    parse_caps,
    parse_whitelist_read,
    pull_name,
    read_body,
    result_key,
    setting_text,
    sha256_of,
)
from ithildinruntime.core.holding import ACCOUNT_SETTINGS
from ithildinruntime.execution.account import Account
from ithildinruntime.execution.account_check import settings_differences
from ithildinruntime.execution.alarms import OUTSIDE_LOST, OUTSIDE_PULL
from ithildinruntime.execution.brokers.faults import Faults, ForeignOrder, OrderFault
from ithildinruntime.execution.outside_pull import OutsidePulls
from ithildinruntime.journal import Journal, SwitchClearNamedEntry
from ithildinruntime.runtime.loop import Item
from tests.support import gates
from tests.support.order_world import Kill, caps_blob
from tests.support.recover_world import RecoverWorld, Waits
from tests.support.sim_world import ACCOUNT, GLD, USO, close_of
from tests.test_close import MOC, closed, traded
from tests.test_close import stage as close_stage
from tests.test_recover import (
    DAYS,
    Other,
    _other_row,
    broker_fill,
    doctored,
    flat_prices,
    journaled,
    page,
    ready,
)

ARN = "arn:aws:iam::000000000000:role/ithildin-paper-execution"
PINNED = {"no_shorting": True, "max_margin_multiplier": "1", "trade_confirm_email": "all"}
PINS = {"crypto_status": ["INACTIVE"], "configuration": PINNED}
# The field that leaves the whitelist unread, where the deployment is paper.
SKIPS = {"whitelist_read": False}
ENTRY = "00000000-0000-4000-8000-000000000041"
# A value no person may read, which a test plants where a setting's value goes.
VALUE = "PA3VALUE0000"


def read(
    crypto: str | None = "INACTIVE",
    configuration: dict[str, object] | None = None,
    whitelist: tuple[str, ...] | None = (),
) -> AccountSettings:
    pairs = PINNED if configuration is None else configuration
    texts = {name: setting_text(value) for name, value in pairs.items()}
    # The configuration's page and then the whitelist's, as the adapter keeps them.
    return AccountSettings(crypto, texts, whitelist, page() * 2, True)


def unread() -> AccountSettings:
    """A read whose caps say the whitelist is not read, so the configuration's page is alone."""
    return replace(read(whitelist=None), received=page())


def pins(section: object = PINS):
    blob = {"format": 1, "account": ACCOUNT, "limits": {}, ACCOUNT_SECTION: section}
    return parse_account_pins(json.dumps(blob).encode(), ACCOUNT)


# The pins


def test_a_blob_with_no_section_pins_nothing() -> None:
    blob = {"format": 1, "account": ACCOUNT, "limits": {}}
    assert parse_account_pins(json.dumps(blob).encode(), ACCOUNT) is None


def test_the_section_reads_each_setting_as_its_text() -> None:
    found = pins()
    assert found is not None
    assert found.crypto == frozenset({"INACTIVE"})
    assert found.configuration == {
        "no_shorting": "true",
        "max_margin_multiplier": '"1"',
        "trade_confirm_email": '"all"',
    }


def written(**top: object) -> bytes:
    return json.dumps({"format": 1, "account": ACCOUNT, "limits": {}} | top).encode()


@pytest.mark.parametrize(
    ("blob", "reads"),
    [
        (written(whitelist_read=False), False),
        (written(whitelist_read=True), True),
        (written(), True),
        (written(whitelist_read="false"), True),
        (written(whitelist_read=0), True),
        (written(whitelist_read=None), True),
        (written(whitelist_read=False, format=2), True),
        (written(whitelist_read=False, account="another"), True),
        (b"not json", True),
    ],
)
def test_only_caps_that_say_false_leave_the_whitelist_unread(blob: bytes, reads: bool) -> None:
    assert parse_whitelist_read(blob, ACCOUNT) is reads


def test_the_limits_and_the_pins_ignore_the_field_so_an_older_release_reads_the_same_caps() -> None:
    caps = ready().caps
    top = {ACCOUNT_SECTION: PINS}
    without, with_it = (caps_blob(caps, ACCOUNT, one) for one in (top, top | SKIPS))
    assert parse_caps(with_it, ACCOUNT) == parse_caps(without, ACCOUNT) == caps
    assert parse_account_pins(with_it, ACCOUNT) == parse_account_pins(without, ACCOUNT)


@pytest.mark.parametrize(
    ("section", "said"),
    [
        (["a list"], "is no JSON object"),
        ({"configuration": {}}, "holds no crypto_status"),
        ({"crypto_status": ["ACTIVE"]}, "holds no configuration"),
        (PINS | {"whitelist": []}, "holds 'whitelist', which this release does not read"),
        (PINS | {"crypto_status": []}, "crypto_status is not a list of one or more"),
        (PINS | {"crypto_status": ["A", "A"]}, "crypto_status is not a list of one or more"),
        (PINS | {"crypto_status": "ACTIVE"}, "crypto_status is not a list of one or more"),
        (PINS | {"crypto_status": [1]}, "crypto_status is not a list of one or more"),
        (PINS | {"configuration": [VALUE]}, "configuration is no JSON object"),
    ],
)
def test_a_section_of_another_shape_halts_naming_no_value(section, said) -> None:
    with pytest.raises(Halt, match=said) as raised:
        pins(section)
    assert VALUE not in raised.value.reason


@pytest.mark.parametrize(
    ("one", "two", "same"),
    [
        (4, 4.0, True),
        (4, Decimal("4.00"), True),
        (4, "4", False),
        (True, "true", False),
        ({"b": 1, "a": 2}, {"a": 2, "b": 1}, True),
        ([1, 2], [2, 1], False),
        (None, "null", False),
    ],
)
def test_a_setting_compares_by_its_json_value(one, two, same) -> None:
    assert (setting_text(one) == setting_text(two)) is same


# The six differences

DIFFERENCES = {
    "1. a setting differs": (
        read(configuration=PINNED | {"no_shorting": False}),
        "the setting no_shorting differs from its pin",
    ),
    "2. a setting the section does not pin": (
        read(configuration=PINNED | {"fractional_trading": True}),
        "the setting fractional_trading is not pinned",
    ),
    "3. a pinned setting is missing": (
        read(configuration={k: v for k, v in PINNED.items() if k != "no_shorting"}),
        "the pinned setting no_shorting is missing from the answer",
    ),
    "4. crypto outside the set": (
        read(crypto="ACTIVE"),
        "the crypto status is outside the set the caps pin",
    ),
    "4. no crypto status": (read(crypto=None), "the crypto status is outside the set the caps pin"),
    "5. a whitelist entry": (read(whitelist=(ENTRY,)), f"the whitelist holds the entry {ENTRY}"),
    "5. an entry with no id": (
        read(whitelist=("",)),
        "the whitelist holds entry 1 of 1, whose id is not shown",
    ),
    "5. a whitelist that is no list": (
        read(whitelist=None),
        "the whitelist of withdrawal addresses is not a list",
    ),
    "5. a whitelist nobody read": (unread(), "the whitelist of withdrawal addresses was not read"),
    "6. no configuration": (
        replace(read(), configuration=None),
        "the broker answered no configuration, where its kind holds one",
    ),
}


@pytest.mark.parametrize("case", DIFFERENCES)
def test_each_difference_is_found_alone(case: str) -> None:
    answer, said = DIFFERENCES[case]
    assert settings_differences(pins(), answer, holds_settings=True) == [said]


def test_a_read_that_matches_every_pin_passes() -> None:
    assert settings_differences(pins(), read(), holds_settings=True) == []
    # A number the broker answers in another form is the same setting.
    same = read(configuration=PINNED | {"no_shorting": True})
    assert settings_differences(pins(), same, holds_settings=True) == []


def test_6_caps_that_pin_nothing_where_the_broker_reports_a_configuration_differ() -> None:
    found = settings_differences(None, read(), holds_settings=True)
    assert found == ["the caps pin no configuration, where the account's broker reports one"]


def test_an_unread_whitelist_passes_only_where_the_caps_say_it_is_not_read() -> None:
    def skipping(given, answer: AccountSettings) -> list[str]:
        return settings_differences(given, answer, holds_settings=True, whitelist_read=False)

    assert skipping(pins(), unread()) == []
    assert settings_differences(None, unread(), holds_settings=True) == [
        "the caps pin no configuration, where the account's broker reports one",
        "the whitelist of withdrawal addresses was not read",
    ]
    # Skipping the read excuses nothing else, an entry that was read included.
    assert skipping(pins(), replace(unread(), crypto="ACTIVE")) == [
        "the crypto status is outside the set the caps pin"
    ]
    for pages in (page(), page() * 2):
        held = replace(read(whitelist=(ENTRY,)), received=pages)
        assert skipping(pins(), held) == [f"the whitelist holds the entry {ENTRY}"]
    # Two pages came, so the whitelist was asked for and its page held no list.
    assert skipping(pins(), read(whitelist=None)) == [
        "the whitelist of withdrawal addresses is not a list"
    ]


NONE = AccountSettings(None, None, (), page(), True)


def test_a_broker_that_holds_no_configuration_passes_with_no_pins() -> None:
    assert settings_differences(None, NONE, holds_settings=False) == []


@pytest.mark.parametrize(
    ("given", "answer", "said"),
    [
        (PINS, NONE, "the caps pin a configuration, which this deployment's broker cannot hold"),
        (None, read(crypto=None), "the broker answered a configuration, which its kind cannot"),
        (None, replace(NONE, crypto="ACTIVE"), "the broker answered a crypto status"),
        (None, replace(NONE, whitelist=(ENTRY,)), f"the whitelist holds the entry {ENTRY}"),
    ],
)
def test_6_the_kind_decides_what_may_be_held_never_the_answer(given, answer, said) -> None:
    found = settings_differences(
        None if given is None else pins(given), answer, holds_settings=False
    )
    assert len(found) == 1 and found[0].startswith(said)


# Recover and the read after the close


def pinned(made: RecoverWorld, section: dict[str, object] = PINS, **top: object) -> RecoverWorld:
    """`made` with the caps blob pinning `section`, written after the days before it."""
    made.caps_top = {ACCOUNT_SECTION: section} | top
    made.store.put(caps_key(ACCOUNT), caps_blob(made.caps, ACCOUNT, made.caps_top))
    return made


def paper_world(answer: AccountSettings) -> tuple[RecoverWorld, object]:
    """Decision 3 ready, on a broker that holds a configuration and answers `answer`."""
    made = pinned(ready())
    brokers = doctored(made, settings=lambda cash, whitelist=True: answer)
    return made, made.stage(brokers=brokers, holds_settings=True)


def test_recover_stores_the_settings_beside_the_account_and_passes_a_match() -> None:
    made, stage = paper_world(read())
    result = made.attempt(stage)
    assert result.halt is None, result.halt
    assert {"account.json", "settings.json"} <= set(made.stored())
    assert result.header.format == RECOVER_SETTINGS_FORMAT == 3
    # Listed among the decision's outputs, right after the read of the account it judges.
    keys = [ref.key for ref in result.outputs]
    assert keys.index(made.key(SETTINGS_OUTPUT)) == keys.index(made.key("account")) + 1


@pytest.mark.parametrize("case", DIFFERENCES)
def test_recover_halts_on_each_difference_and_holds_the_account(case: str) -> None:
    answer, said = DIFFERENCES[case]
    made, stage = paper_world(answer)
    result = made.attempt(stage)
    assert result.halt is not None and said in result.halt.reason
    key = made.key(SETTINGS_OUTPUT)
    assert f"as {key} holds them" in result.halt.reason
    assert "settings.json" in made.stored()
    assert "hold" in made.kinds(made.before)
    assert ACCOUNT_SETTINGS in json.dumps([r["body"] for r in made.rows()])
    # The halt names the caps that judged it. The stored read does not, so a resumed attempt that
    # never reads them stores the same file.
    assert caps_key(ACCOUNT) in result.header.inputs
    assert (
        caps_key(ACCOUNT) not in decode_output(made.store.blobs[key], AccountSettings).header.inputs
    )


def asked_by(made: RecoverWorld, paper: bool = True) -> tuple[list[bool], object]:
    """A stage on a broker that answers as it is asked, and whether each ask had the whitelist."""
    asks, brokers = asking(made)
    return asks, made.stage(brokers=brokers, holds_settings=True, may_skip_whitelist=paper)


def asking(made: RecoverWorld) -> tuple[list[bool], object]:
    asks: list[bool] = []

    def answers(cash: object, whitelist: bool = True) -> AccountSettings:
        asks.append(whitelist)
        return read() if whitelist else unread()

    return asks, doctored(made, settings=answers)


@pytest.mark.parametrize(
    ("top", "paper", "asked"),
    [
        ({}, True, True),
        (SKIPS, True, False),
        # Live's caps written as a copy of paper's, field and all, still have the whitelist read.
        (SKIPS | {"release_needs_blob": False}, False, True),
    ],
    ids=["paper's say nothing", "paper's skip it", "live's copied from paper's"],
)
def test_recover_asks_for_the_whitelist_unless_papers_caps_say_not(top, paper, asked) -> None:
    made = pinned(ready(), **top)
    asks, stage = asked_by(made, paper)
    result = made.attempt(stage)
    assert result.halt is None, result.halt
    assert asks == [asked]
    (stored,) = decode_output(made.store.blobs[made.key(SETTINGS_OUTPUT)], AccountSettings).entries
    assert stored.whitelist_unread is not asked


def test_caps_whose_section_is_refused_halt_once_the_settings_are_stored_and_are_named() -> None:
    made = pinned(ready(), PINS | {"another": 1})
    asks, stage = asked_by(made)
    result = made.attempt(stage)
    assert result.halt is not None and "holds 'another'" in result.halt.reason
    assert asks == [True] and "settings.json" in made.stored()
    assert caps_key(ACCOUNT) in result.header.inputs


def killed(made: RecoverWorld, stage: object, at: str) -> None:
    """One attempt whose process dies once the file `at` landed, and the next one's start."""

    def kill(number: int, op: str, key: str) -> None:
        if op == "create" and key.endswith(at):
            raise Kill

    made.store.after = kill
    with pytest.raises(Kill):
        made.attempt(stage)
    made.store.after = lambda number, op, key: None
    made.restart()


@pytest.mark.parametrize("skipped", [True, False])
def test_a_resumed_recover_asks_as_the_read_it_resumes_whatever_the_caps_say_now(skipped) -> None:
    """The stored capture decides, so caps written between two attempts change no judgement."""
    made = pinned(ready(), whitelist_read=not skipped)
    asks, stage = asked_by(made)
    killed(made, stage, "/caps.json")
    pinned(made, whitelist_read=skipped)
    again, stage = asked_by(made)
    result = made.attempt(stage)
    assert result.halt is None, result.halt
    assert asks == again == [not skipped]


@pytest.mark.parametrize("skipped", [True, False])
def test_caps_rewritten_before_the_caps_file_judge_the_first_read(skipped) -> None:
    """Before the caps file lands nothing has judged the settings, so the caps as they stand do."""
    made = pinned(ready(), whitelist_read=not skipped)
    _, stage = asked_by(made)
    killed(made, stage, "/settings.json")
    pinned(made, whitelist_read=skipped)
    again, stage = asked_by(made)
    result = made.attempt(stage)
    assert again == [skipped]
    if not skipped:
        assert result.halt is None, result.halt
        return
    assert result.halt is not None
    assert "the whitelist of withdrawal addresses was not read" in result.halt.reason
    assert "hold" in made.kinds(made.before)


@pytest.mark.parametrize(
    ("before", "after", "halts"),
    [
        (PINS | {"crypto_status": ["ACTIVE"]}, PINS, True),
        (PINS, PINS | {"crypto_status": ["ACTIVE"]}, False),
    ],
    ids=["the first read's fail", "the first read's pass"],
)
def test_caps_rewritten_while_the_broker_answers_judge_nothing_and_are_not_named(
    before, after, halts
) -> None:
    """One read of the caps judges the settings and is what the stage's caps file came from."""
    made = pinned(ready(), before)
    caps = made.caps
    first = sha256_of(made.store.blobs[caps_key(ACCOUNT)])

    def answers(cash: object, whitelist: bool = True) -> AccountSettings:
        made.caps_top = {ACCOUNT_SECTION: after}
        made.rewrite_caps(max_open_orders=caps.max_open_orders + 1)
        return read()

    result = made.attempt(made.stage(brokers=doctored(made, settings=answers), holds_settings=True))
    assert (result.halt is not None) is halts, result.halt
    assert result.header.inputs[caps_key(ACCOUNT)] == first
    assert first != sha256_of(made.store.blobs[caps_key(ACCOUNT)])
    if not halts:
        stored = decode_output(made.store.blobs[made.key("caps")], HardCaps)
        assert stored.header.inputs[caps_key(ACCOUNT)] == first
        assert stored.entries == (caps,)


def test_caps_another_instance_stored_from_a_rewritten_blob_halt_this_attempt() -> None:
    """Two instances overlap while the owner narrows the pins. The other's result may stand, so
    this attempt holds the account, and no order goes out on settings the stored caps refuse."""
    made = pinned(ready(), PINS | {"crypto_status": ["ACTIVE", "INACTIVE"]})
    other = Other(made)
    seen: list[object] = []

    def answers(cash: object, whitelist: bool = True) -> AccountSettings:
        if not seen:
            seen.append(None)
            pinned(made)
            seen[0] = other.attempt(
                lambda world: world.stage(
                    brokers=doctored(world, settings=lambda cash, whitelist=True: read()),
                    holds_settings=True,
                )
            )
        return read(crypto="ACTIVE")

    result = made.attempt(made.stage(brokers=doctored(made, settings=answers), holds_settings=True))
    assert seen[0] is not None and seen[0].halt is None, seen[0]
    assert result.halt is not None
    assert "came from another caps blob than the one this attempt judged" in result.halt.reason
    assert "ACTIVE" not in result.halt.reason
    assert ACCOUNT_SETTINGS in json.dumps([r["body"] for r in made.rows()])


@pytest.mark.parametrize(
    ("now", "later", "said"),
    [
        (False, replace(unread(), crypto="ACTIVE"), "the crypto status is outside the set"),
        (True, read(whitelist=(ENTRY,)), f"the whitelist holds the entry {ENTRY}"),
    ],
    ids=["still skipped", "now read"],
)
def test_a_later_read_after_an_unread_first_is_judged_too(now, later, said) -> None:
    made = pinned(ready(), **SKIPS)
    _, stage = asked_by(made)
    killed(made, stage, "/settings.json")
    pinned(made, whitelist_read=now)
    brokers = doctored(made, settings=lambda cash, whitelist=True: later)
    result = made.attempt(made.stage(brokers=brokers, holds_settings=True, may_skip_whitelist=True))
    assert result.halt is not None and f"in a later read, {said}" in result.halt.reason


ADDRESS = "0x9f3a00000000000000000000000000000000f0a"


# A lower case withdrawal address, as bech32 writes one, which a broker could make a name of.
LOWER = "bc1qprobe7x0000000000000000000000000000zz"


@pytest.mark.parametrize(
    ("answer", "shown"),
    [
        (read(whitelist=(ADDRESS,)), ["the whitelist holds entry 1 of 1, whose id is not shown"]),
        (
            read(configuration={VALUE: True, **PINNED, LOWER: True, "fractional_trading": True}),
            [
                "the setting 1 of 6 by name order, whose name is not shown, is not pinned",
                "the setting 2 of 6 by name order, whose name is not shown, is not pinned",
                "the setting fractional_trading is not pinned",
            ],
        ),
    ],
    ids=["an address as an id", "an account number and an address as names"],
)
def test_broker_text_a_halt_shows_is_only_a_uuid_or_a_documented_name(answer, shown) -> None:
    assert settings_differences(pins(), answer, holds_settings=True) == shown
    made, stage = paper_world(answer)
    result = made.attempt(stage)
    assert result.halt is not None and "; ".join(shown) in result.halt.reason
    seen = result.halt.reason + str(made.alarms.sent) + json.dumps([r["body"] for r in made.rows()])
    for planted in (ADDRESS, VALUE, LOWER):
        assert planted[:6] not in seen


def test_a_second_read_that_moved_names_no_value_in_its_page() -> None:
    """A standby's or a rerun's read that differs is described by what moved, never its value."""
    made, stage = resumed(read(configuration=PINNED | {"no_shorting": VALUE}), at="/settings.json")
    result = made.attempt(stage)
    assert result.halt is not None
    paged = [a for a in made.alarms.sent if "These differ" in a]
    assert paged and "These differ: the configuration" in paged[-1]
    assert VALUE not in result.halt.reason + str(made.alarms.sent)


def test_no_value_of_the_accounts_reaches_a_halt_or_a_page() -> None:
    answer = read(configuration=PINNED | {"no_shorting": VALUE, "other": VALUE})
    made, stage = paper_world(answer)
    result = made.attempt(stage)
    assert result.halt is not None
    assert VALUE not in result.halt.reason + str(made.alarms.sent)


def resumed(
    later: AccountSettings, at: str = "/caps.json", first: AccountSettings | None = None
) -> tuple[RecoverWorld, object]:
    """Decision 3's recover killed once the file `at` landed, then a new process reading `later`.

    The killed process read `first`, which matches the pins unless it says other.
    """
    answers = [read() if first is None else first]
    made = pinned(ready())
    brokers = doctored(made, settings=lambda cash, whitelist=True: answers[0])
    stage = made.stage(brokers=brokers, holds_settings=True)

    killed(made, stage, at)
    answers[0] = later
    return made, made.stage(
        brokers=doctored(made, settings=lambda cash, whitelist=True: answers[0]),
        holds_settings=True,
    )


def test_a_resumed_recover_judges_by_the_caps_it_stored_not_the_blob() -> None:
    """The caps file follows a pass, so a rerun with the same settings passes on a deleted blob."""
    made, stage = resumed(read())
    made.store.drop(caps_key(ACCOUNT))
    result = made.attempt(stage)
    assert result.halt is None, result.halt


def test_a_resumed_recover_whose_settings_moved_halts_and_holds() -> None:
    made, stage = resumed(read(whitelist=(ENTRY,)))
    result = made.attempt(stage)
    assert result.halt is not None
    assert "settings changed between two attempts at one decision" in result.halt.reason
    assert f"as {made.key(SETTINGS_OUTPUT)} holds it" in result.halt.reason
    assert "settings.attempt-2.json holds the later" in result.halt.reason
    assert "hold" in made.kinds(made.before)
    assert ACCOUNT_SETTINGS in json.dumps([r["body"] for r in made.rows()])


def test_a_rerun_before_the_caps_file_judges_a_second_read_that_differs() -> None:
    """Killed once the settings landed and before the caps file, the rerun's new read is judged."""
    made, stage = resumed(read(whitelist=(ENTRY,)), at="/settings.json")
    result = made.attempt(stage)
    assert result.halt is not None
    assert f"in a later read, the whitelist holds the entry {ENTRY}" in result.halt.reason
    assert "settings.attempt-2.json holds it:" in result.halt.reason
    assert "hold" in made.kinds(made.before)


def test_a_later_read_that_adds_no_difference_names_only_the_first() -> None:
    """Both reads differ from the same pin, so the halt sends a person to the first alone."""
    moved = {**PINNED, "no_shorting": False}
    made, stage = resumed(
        read(configuration={**PINNED, "no_shorting": "no"}),
        at="/settings.json",
        first=read(configuration=moved),
    )
    result = made.attempt(stage)
    assert result.halt is not None
    assert "the setting no_shorting differs from its pin" in result.halt.reason
    assert "in a later read" not in result.halt.reason
    assert "settings.attempt-2.json" not in result.halt.reason
    assert f"as {made.key(SETTINGS_OUTPUT)} holds them: " in result.halt.reason


def test_a_settings_read_that_fails_halts_the_decision() -> None:
    def fails(cash, whitelist=True):
        raise BrokerUnavailable("settings", TimeoutError())

    made = pinned(ready())
    result = made.attempt(made.stage(brokers=doctored(made, settings=fails), holds_settings=True))
    assert result.halt is not None
    assert "the broker's settings failed with TimeoutError" in result.halt.reason
    # The halt names the caps, which say what the read asked for.
    assert caps_key(ACCOUNT) in result.header.inputs


def test_shadow_reads_the_simulated_none_and_passes_with_no_pins() -> None:
    made = ready()
    result = made.attempt()
    assert result.halt is None, result.halt
    assert {"account.json", "settings.json"} <= set(made.stored())


def test_shadow_caps_that_pin_a_configuration_halt() -> None:
    made = pinned(ready())
    result = made.attempt()
    assert result.halt is not None
    assert "which this deployment's broker cannot hold" in result.halt.reason


# The pull of the kill switch


def unmatched(caller=lambda: ARN, **changes: object) -> tuple[RecoverWorld, object]:
    """Decision 3 ready, whose broker lists a fill of an order the platform never sent."""
    made = ready(caller=caller, **changes)
    odd = broker_fill(made, broker_order_id="b-unknown")
    fills = FillsRead((odd,), page(), True)
    return made, made.stage(brokers=doctored(made, fills=lambda since: fills))


def own_reason(seq: int) -> str:
    """The reason execution's pull for the unmatched entry `seq` carries."""
    return (
        f"execution: entry {seq} keeps an order or fill the platform did not send, so the "
        "account is stopped and what rests at the broker is cancelled"
    )


def switch(made: RecoverWorld):
    return read_body(made.store.blobs[kill_switch_key(ACCOUNT)], ACCOUNT)


def pulls(made: RecoverWorld) -> list[dict]:
    return [r["body"] for r in made.rows() if r["body"]["kind"] == "switch_pull_named"]


def test_an_unmatched_fill_creates_the_switch_and_journals_the_pull_once() -> None:
    made, stage = unmatched()
    result = made.attempt(stage)
    assert result.halt is not None and "unmatched fill" in result.halt.reason
    (seq,) = [r["seq"] for r in made.rows() if r["body"]["kind"] == "unmatched_fill"]
    name = pull_name(seq)
    assert list(switch(made)) == [name]
    (pull,) = pulls(made)
    assert (pull["name"], pull["created"], pull["by"]) == (name, True, ARN)
    assert pull["nonce"] == switch(made)[name].pulls[-1].nonce
    # The next decision finds the pull made, and pulls nothing again.
    stored = made.store.blobs[kill_switch_key(ACCOUNT)]
    made.prepare(close_of(DAYS[4]))
    made.attempt(stage)
    assert len(pulls(made)) == 1
    assert made.store.blobs[kill_switch_key(ACCOUNT)] == stored


def test_a_switch_that_stands_is_never_written_over_and_the_pull_stays_owed() -> None:
    made, stage = unmatched()
    other = SwitchPull("a person's own reason", close_of(DAYS[2]), "ab" * 8)
    standing = body_bytes(ACCOUNT, {"drill": SwitchEntry((other,))})
    made.store.put(kill_switch_key(ACCOUNT), standing)
    result = made.attempt(stage)
    assert result.halt is not None
    assert made.store.blobs[kill_switch_key(ACCOUNT)] == standing
    assert pulls(made) == []
    assert not any(a for a in made.alarms.sent if "pull" in a)
    # Once a person clears it, the next read creates the switch under the pull's name.
    del made.store.blobs[kill_switch_key(ACCOUNT)]
    made.attempt(stage)
    assert len(switch(made)) == 1 and len(pulls(made)) == 1


def test_a_body_that_holds_the_pull_is_journaled_rather_than_pulled_again() -> None:
    made, stage = unmatched()
    key = kill_switch_key(ACCOUNT)

    def refuse(number: int, op: str, at: str) -> None:
        if op == "create" and at == key:
            raise StoreError(key, "503 SlowDown")

    made.store.before = refuse
    made.attempt(stage)
    (seq,) = [r["seq"] for r in made.rows() if r["body"]["kind"] == "unmatched_fill"]
    assert pulls(made) == []
    # A process that wrote the blob and died before its entry left this body standing.
    pull = SwitchPull(own_reason(seq), close_of(DAYS[3]), "cd" * 8)
    body = body_bytes(ACCOUNT, {pull_name(seq): SwitchEntry((pull,))})
    made.store.put(key, body)
    made.store.before = lambda number, op, at: None
    made.attempt(stage)
    (journaled,) = pulls(made)
    assert (journaled["name"], journaled["created"]) == (pull_name(seq), False)
    assert journaled["nonce"] == "cd" * 8
    assert made.store.blobs[key] == body


def test_a_create_the_store_refuses_pages_once_and_leaves_the_pull_owed() -> None:
    made, stage = unmatched()
    key = kill_switch_key(ACCOUNT)

    def refuse(number: int, op: str, at: str) -> None:
        if op == "create" and at == key:
            raise StoreError(key, "403 AccessDenied: the store's own text")

    made.store.before = refuse
    result = made.attempt(stage)
    assert result.halt is not None
    assert "the switch could not be created (StoreError 403 AccessDenied)" in result.halt.reason
    assert "ithildin switch pull --account" in result.halt.reason
    paged = [a for a in made.alarms.sent if "could not be created" in a]
    assert len(paged) == 1
    assert key not in made.store.blobs and pulls(made) == []
    # The same process pages it once, however many reads meet it.
    made.attempt(stage)
    assert len([a for a in made.alarms.sent if "could not be created" in a]) == 1
    assert OUTSIDE_PULL.cause == "execution.outside-pull"


def test_a_pull_a_person_cleared_is_not_pulled_again() -> None:
    made, stage = unmatched()
    made.attempt(stage)
    (pull,) = pulls(made)
    # A person's clear deletes the blob and journals the clear of the pull's name.
    del made.store.blobs[kill_switch_key(ACCOUNT)]
    at = made.clock.at.replace(microsecond=0)
    made._record(
        SwitchClearNamedEntry(pull["switch"], at, pull["name"], pull["nonce"], "seen to", ARN)
    )
    made.attempt(stage)
    assert kill_switch_key(ACCOUNT) not in made.store.blobs
    assert len(pulls(made)) == 1


def test_an_account_given_no_caller_pulls_nothing() -> None:
    made, stage = unmatched(caller=None)
    made.attempt(stage)
    assert kill_switch_key(ACCOUNT) not in made.store.blobs


def test_a_caller_sts_cannot_answer_leaves_the_pull_unjournaled_and_pages_once() -> None:
    def unknown() -> str:
        raise RuntimeError("no answer")

    made, stage = unmatched(caller=unknown)
    result = made.attempt(stage)
    assert result.halt is not None and "STS named no login" in result.halt.reason
    assert "It needs no pull by hand" in result.halt.reason
    assert kill_switch_key(ACCOUNT) in made.store.blobs and pulls(made) == []
    made.attempt(stage)
    assert len([a for a in made.alarms.sent if "STS named no login" in a]) == 1


def test_a_pull_a_person_cleared_before_any_pull_was_journaled_is_not_pulled_again() -> None:
    """The case the clear is for: the switch stood with no entry, and a person cleared it."""
    sts = [False]

    def caller() -> str:
        if not sts[0]:
            raise RuntimeError("no answer")
        return ARN

    made, stage = unmatched(caller=caller)
    made.attempt(stage)
    key = kill_switch_key(ACCOUNT)
    ((name, entry),) = switch(made).items()
    assert pulls(made) == []
    stored = made.store.head(key)
    made._record(
        SwitchClearNamedEntry(
            stored.etag, stored.stored_at, name, entry.pulls[-1].nonce, "seen to", ARN
        )
    )
    del made.store.blobs[key]
    sts[0] = True
    made.attempt(stage)
    assert key not in made.store.blobs and pulls(made) == []


def test_a_clear_that_lands_between_the_journal_read_and_the_head_is_not_pulled_over() -> None:
    """A person's clear journals, then deletes, after the pass read the journal."""
    made, stage = unmatched()
    key = kill_switch_key(ACCOUNT)

    def refuse(number: int, op: str, at: str) -> None:
        if op == "create" and at == key:
            raise StoreError(key, "503 SlowDown")

    made.store.before = refuse
    made.attempt(stage)
    (seq,) = [r["seq"] for r in made.rows() if r["body"]["kind"] == "unmatched_fill"]
    name = pull_name(seq)
    # A process created the switch and ended before its entry.
    pull = SwitchPull(own_reason(seq), close_of(DAYS[3]), "cd" * 8)
    made.store.put(key, body_bytes(ACCOUNT, {name: SwitchEntry((pull,))}))
    armed = [True]

    def clear_first(number: int, op: str, at: str) -> None:
        if armed[0] and op == "head" and at == key:
            armed[0] = False
            stored = made.store.head(key)
            made._record(
                SwitchClearNamedEntry(stored.etag, stored.stored_at, name, "cd" * 8, "seen to", ARN)
            )
            del made.store.blobs[key]

    made.store.before = clear_first
    made.attempt(stage)
    assert key not in made.store.blobs and pulls(made) == []


def failing_after_the_head(made: RecoverWorld) -> None:
    """Fail every list of the store once the pass has found no switch, as a journal outage."""
    key = kill_switch_key(ACCOUNT)
    armed = [False]

    def refuse(number: int, op: str, at: str) -> None:
        if op == "head" and at == key:
            armed[0] = True
        elif armed[0] and op == "list":
            raise StoreError(at, "503 SlowDown")

    made.store.before = refuse


def test_a_journal_that_fails_just_before_the_create_still_pulls_the_switch() -> None:
    """A read that cannot show a clear leaves the pull owed, so the stop goes up."""
    made, stage = unmatched()
    failing_after_the_head(made)
    result = made.attempt(stage)
    assert result.halt is not None
    assert "a kill switch pull may not be journaled: StoreError" in result.halt.reason
    assert "It needs no pull by hand" in result.halt.reason
    assert kill_switch_key(ACCOUNT) in made.store.blobs
    # A rerun of the decision journals the pull from the switch's body.
    made.store.before = lambda n, op, at: None
    made.attempt(stage)
    assert len(pulls(made)) == 1 and pulls(made)[0]["created"] is False


def test_a_journal_that_halts_just_before_the_create_still_pulls_the_switch() -> None:
    """A journal whose check halts shows no clear either, so the stop goes up."""
    made, stage = unmatched()
    key = kill_switch_key(ACCOUNT)
    armed = [False, True]

    def refuse(number: int, op: str, at: str) -> None:
        if op == "head" and at == key:
            armed[0] = True
        elif armed[0] and armed[1] and op == "list":
            armed[1] = False
            raise Halt("entry 9 is folded after entry 8")

    made.store.before = refuse
    made.attempt(stage)
    assert key in made.store.blobs
    assert [p["created"] for p in pulls(made)] == [True]


def test_a_journal_that_fails_once_the_entry_lands_still_pulls_the_switch() -> None:
    """The pull reads the caller's view, so a journal that fails after the entry stops nothing."""
    made, stage = unmatched()
    armed = [False]

    def landed(number: int, op: str, at: str) -> None:
        if op == "create" and b'"unmatched_fill"' in made.store.blobs.get(at, b""):
            armed[0] = True

    def refuse(number: int, op: str, at: str) -> None:
        if armed[0] and op == "list":
            raise StoreError(at, "503 SlowDown")

    made.store.after = landed
    made.store.before = refuse
    result = made.attempt(stage)
    assert result.halt is not None
    assert kill_switch_key(ACCOUNT) in made.store.blobs


def refusing_once_one_lands(
    made: RecoverWorld, kind: bytes, op_failed: str = "create", halt: bool = False
) -> None:
    """Fail each journal `op_failed` once an entry of `kind` landed, the switch's create apart.

    It fails as a store that does not answer, or as a halt where `halt` says so.
    """
    key = kill_switch_key(ACCOUNT)
    armed = [False]

    def landed(number: int, op: str, at: str) -> None:
        if op == "create" and b'"' + kind + b'"' in made.store.blobs.get(at, b""):
            armed[0] = True

    def refuse(number: int, op: str, at: str) -> None:
        if armed[0] and op == op_failed and at != key:
            if halt:
                armed[0] = False
                raise Halt("entry 21 cannot be written")
            raise StoreError(at, "503 SlowDown")

    made.store.after = landed
    made.store.before = refuse


def test_a_read_whose_later_write_fails_still_pulls_for_the_entry_that_landed() -> None:
    """Two outside fills, the journal failing once the first lands, still pull the switch."""
    made = ready(caller=lambda: ARN)
    odd = broker_fill(made, broker_order_id="b-unknown")
    other = broker_fill(made, broker_order_id="b-unknown-2")
    fills = FillsRead((odd, other), page(), True)
    stage = made.stage(brokers=doctored(made, fills=lambda since: fills))
    refusing_once_one_lands(made, b"unmatched_fill")
    result = made.attempt(stage)
    assert result.halt is not None
    assert len([r for r in made.rows() if r["body"]["kind"] == "unmatched_fill"]) == 1
    assert kill_switch_key(ACCOUNT) in made.store.blobs
    # The pull's own journal failed too, and its outage does not take the write's place.
    assert result.halt.reason.startswith("a unmatched_fill was not stored in the journal")


def test_a_read_whose_later_write_halts_still_pulls_for_the_entry_that_landed() -> None:
    """A halt after the entry, which ordinary broker data can raise too, still pulls first."""
    made = ready(caller=lambda: ARN)
    odd = broker_fill(made, broker_order_id="b-unknown")
    other = broker_fill(made, broker_order_id="b-unknown-2")
    fills = FillsRead((odd, other), page(), True)
    stage = made.stage(brokers=doctored(made, fills=lambda since: fills))
    refusing_once_one_lands(made, b"unmatched_fill", halt=True)
    result = made.attempt(stage)
    assert result.halt is not None and "entry 21 cannot be written" in result.halt.reason
    assert kill_switch_key(ACCOUNT) in made.store.blobs


def losing_the_answer(made: RecoverWorld, kind: bytes, lasting: bool = False) -> None:
    """Lose the answer to the create that lands the first entry of `kind`.

    Where `lasting`, the journal then answers no create or list, the switch's
    own key apart.
    """
    key = kill_switch_key(ACCOUNT)
    lost = [False]

    def lose(number: int, op: str, at: str) -> None:
        if not lost[0] and op == "create" and b'"' + kind + b'"' in made.store.blobs.get(at, b""):
            lost[0] = True
            raise StoreError(at, "503 SlowDown")

    def refuse(number: int, op: str, at: str) -> None:
        if lasting and lost[0] and op in {"create", "list"} and at != key:
            raise StoreError(at, "503 SlowDown")

    made.store.after = lose
    made.store.before = refuse


def outside_fill() -> tuple[RecoverWorld, object]:
    """A read that holds one fill the platform did not send."""
    made = ready(caller=lambda: ARN)
    fills = FillsRead((broker_fill(made, broker_order_id="b-unknown"),), page(), True)
    return made, made.stage(brokers=doctored(made, fills=lambda since: fills))


def test_a_read_whose_entry_lands_with_its_answer_lost_still_pulls_the_switch() -> None:
    """The pull reads the journal again, so it finds the entry whose answer was lost."""
    made, stage = outside_fill()
    losing_the_answer(made, b"unmatched_fill")
    result = made.attempt(stage)
    assert result.halt is not None
    assert [r["body"]["kind"] for r in made.rows()].count("unmatched_fill") == 1
    assert kill_switch_key(ACCOUNT) in made.store.blobs


def test_an_outage_on_any_other_entry_gives_no_pull_by_hand() -> None:
    """Only an unmatched order or fill owes a pull, so another entry's outage names none."""
    made = ready(caller=lambda: ARN)
    stage = made.stage()
    losing_the_answer(made, b"read", lasting=True)
    result = made.attempt(stage)
    assert result.halt is not None and "a read was not stored in the journal" in result.halt.reason
    assert "may have landed" not in result.halt.reason + str(made.alarms.sent)


def test_a_lost_answer_on_a_journal_that_stays_down_gives_the_pull_by_hand() -> None:
    """No view can hold the entry, so the halt names the pull it may owe and its command."""
    made, stage = outside_fill()
    losing_the_answer(made, b"unmatched_fill", lasting=True)
    result = made.attempt(stage)
    assert result.halt is not None
    assert kill_switch_key(ACCOUNT) not in made.store.blobs
    (row,) = [r for r in made.rows() if r["body"]["kind"] == "unmatched_fill"]
    name = f"outside-{row['seq']}"
    assert f"The unmatched_fill may have landed as entry {row['seq']}" in result.halt.reason
    assert f"Where entry {row['seq']} is an unmatched order or fill" in result.halt.reason
    # The pull is owed until the entry's own line shows, since a person's fallback pull under
    # another name makes the switch show without it.
    assert f"prints no `kill switch entry {name}` line" in result.halt.reason
    assert f"ithildin switch pull --account {ACCOUNT} --name {name}" in result.halt.reason
    # The words page as a kind of their own under the pull's name, so neither the store's outage
    # page nor a later page that the pull did not land holds them back.
    lost = [a for a in made.alarms.alarms if f"may have landed as entry {row['seq']}" in a.reason]
    own = [a for a in lost if a.cause == f"{OUTSIDE_LOST.cause}:{name}:{ACCOUNT}"]
    assert len(lost) == 2 and len(own) == 1 and own[0].row == OUTSIDE_LOST.row


def lookup_of(rows: int) -> tuple[RecoverWorld, object]:
    """Decision 2 ready, whose lookup of day 1's lost order answers `rows` rows it cannot match."""
    world = RecoverWorld(flat_prices(), caller=lambda: ARN)
    at = close_of(DAYS[1])
    one, _ = world.decide(at, world.orders(at, [(10, GLD), (-20, USO)]))
    world.faults = Faults(orders={one.client_order_id: OrderFault.LOSE_ANSWER})
    world.restart()
    world.send(one)
    journaled(world, ("intent", 2))
    world.faults = Faults()
    world.restart()
    world.prepare(close_of(DAYS[2]))
    found = _other_row(world)
    (row,) = found.rows
    kept = (row, replace(row, broker_order_id="b-second"))[:rows]
    answer = replace(found, rows=kept)
    return world, world.stage(brokers=doctored(world, find_order=lambda *a: answer))


def test_a_lookup_whose_second_row_fails_still_pulls_for_the_first() -> None:
    """A lookup that keeps two rows, the journal failing after the first, still pulls the switch."""
    world, stage = lookup_of(2)
    refusing_once_one_lands(world, b"unmatched_order")
    result = world.attempt(stage)
    assert result.halt is not None
    assert len([r for r in world.rows() if r["body"]["kind"] == "unmatched_order"]) == 1
    assert kill_switch_key(ACCOUNT) in world.store.blobs
    # The pull's own journal failed too, and its outage does not take the write's place.
    assert "the unmatched_order of " in result.halt.reason
    assert "a kill switch pull may not be journaled" not in result.halt.reason


def test_a_lookup_whose_journal_fails_once_its_row_lands_still_pulls_the_switch() -> None:
    """The lookup's pull starts from the view its own write gave, so a failed read stops nothing."""
    world, stage = lookup_of(1)
    refusing_once_one_lands(world, b"unmatched_order", "list")
    result = world.attempt(stage)
    assert result.halt is not None
    assert kill_switch_key(ACCOUNT) in world.store.blobs


def test_a_lookup_whose_row_lands_with_its_answer_lost_still_pulls_the_switch() -> None:
    """The lookup reads the journal again after a write fails, so it finds the lost row."""
    world, stage = lookup_of(1)
    losing_the_answer(world, b"unmatched_order")
    result = world.attempt(stage)
    assert result.halt is not None
    assert [r["body"]["kind"] for r in world.rows()].count("unmatched_order") == 1
    assert kill_switch_key(ACCOUNT) in world.store.blobs


def test_a_lookup_whose_row_is_lost_on_a_journal_that_stays_down_gives_the_pull_by_hand() -> None:
    world, stage = lookup_of(1)
    losing_the_answer(world, b"unmatched_order", lasting=True)
    result = world.attempt(stage)
    assert result.halt is not None
    assert kill_switch_key(ACCOUNT) not in world.store.blobs
    (row,) = [r for r in world.rows() if r["body"]["kind"] == "unmatched_order"]
    name = f"outside-{row['seq']}"
    assert f"The unmatched_order may have landed as entry {row['seq']}" in result.halt.reason
    assert f"prints no `kill switch entry {name}` line" in result.halt.reason
    assert f"ithildin switch pull --account {ACCOUNT} --name {name}" in result.halt.reason


def test_two_processes_that_race_the_create_journal_one_pull() -> None:
    """A second process's whole pass, run inside the first's create, leaves one pull journaled."""
    made, stage = unmatched()
    key = kill_switch_key(ACCOUNT)

    def refuse(number: int, op: str, at: str) -> None:
        if op == "create" and at == key:
            raise StoreError(key, "503 SlowDown")

    made.store.before = refuse
    made.attempt(stage)
    assert key not in made.store.blobs
    other = Journal(made.store, ACCOUNT, "9" * 32)
    second = OutsidePulls(made.store, ACCOUNT, made.clock, lambda: ARN, lambda words: "")
    fired = [False]

    def race(number: int, op: str, at: str) -> None:
        if op == "create" and at == key and not fired[0]:
            fired[0] = True
            made.store.quiet = True
            try:
                second.pull_owed(
                    other.view(),
                    other.view,
                    lambda view, record: other.record(view, record, made.clock.at)[1],
                )
            finally:
                made.store.quiet = False

    made.store.before = race
    made.attempt(stage)
    assert fired[0] and key in made.store.blobs
    assert len(pulls(made)) == 1


def test_a_lookup_whose_pull_meets_an_outage_raises_it_as_one() -> None:
    """The pull's outage stays an outage, so recover stops settling, as any read's outage does."""
    world = RecoverWorld(flat_prices(), caller=lambda: ARN)
    at = close_of(DAYS[1])
    one, _ = world.decide(at, world.orders(at, [(10, GLD), (-20, USO)]))
    world.faults = Faults(orders={one.client_order_id: OrderFault.LOSE_ANSWER})
    world.restart()
    world.send(one)
    journaled(world, ("intent", 2))
    world.faults = Faults()
    world.restart()
    world.prepare(close_of(DAYS[2]))
    answer = _other_row(world)
    stage = world.stage(brokers=doctored(world, find_order=lambda *a: answer))
    key = kill_switch_key(ACCOUNT)
    # The journal fails once the switch is created, until the pull's outage pages, so only the
    # pull meets it. A pull whose outage were read as a halt would let the decision read on, and
    # this fault would then answer, so the decision would settle and the test would fail.
    state: dict[str, object] = {"armed": False, "sent": 0}

    def refuse(number: int, op: str, at: str) -> None:
        if op == "create" and at == key:
            state.update(armed=True, sent=len(world.alarms.sent))
        elif state["armed"] and op == "list":
            if len(world.alarms.sent) > state["sent"]:
                state["armed"] = False
                return
            raise StoreError(at, "503 SlowDown")

    world.store.before = refuse
    result = world.attempt(stage)
    assert result.halt is not None
    assert "a kill switch pull may not be journaled: StoreError" in result.halt.reason
    assert "It needs no pull by hand" in result.halt.reason
    assert "Nothing more is settled of the decisions at" in result.halt.reason
    assert kill_switch_key(ACCOUNT) in world.store.blobs


@pytest.mark.parametrize("ours", [True, False], ids=["execution's and a person's", "a person's"])
def test_a_pass_journals_executions_own_pull_and_never_a_persons(ours: bool) -> None:
    made, stage = unmatched()
    key = kill_switch_key(ACCOUNT)

    def refuse(number: int, op: str, at: str) -> None:
        if op == "create" and at == key:
            raise StoreError(key, "503 SlowDown")

    made.store.before = refuse
    made.attempt(stage)
    (seq,) = [r["seq"] for r in made.rows() if r["body"]["kind"] == "unmatched_fill"]
    name = pull_name(seq)
    own = SwitchPull(own_reason(seq), close_of(DAYS[3]), "cd" * 16)
    person = SwitchPull("pulled by hand from the page", close_of(DAYS[3]), "ab" * 16)
    entry = SwitchEntry((own, person) if ours else (person,))
    made.store.put(key, body_bytes(ACCOUNT, {name: entry}))
    made.store.before = lambda n, op, at: None
    made.attempt(stage)
    assert [p["nonce"] for p in pulls(made)] == (["cd" * 16] if ours else [])


def test_a_switch_that_cannot_be_read_pages_once_and_leaves_the_pull_owed() -> None:
    made, stage = unmatched()
    key = kill_switch_key(ACCOUNT)

    def refuse(number: int, op: str, at: str) -> None:
        if op == "head" and at == key:
            raise StoreError(key, "500 InternalError")

    made.store.before = refuse
    result = made.attempt(stage)
    assert result.halt is not None and "the switch could not be read" in result.halt.reason
    assert "ithildin switch pull --account" in result.halt.reason
    assert len([a for a in made.alarms.sent if "the switch could not be read" in a]) == 1
    assert key not in made.store.blobs and pulls(made) == []


def test_an_order_the_platform_did_not_send_pulls_the_switch_at_the_close() -> None:
    """An outside order resting at the broker, the case a stolen key makes, pulls at once."""
    world, _ = traded((5, GLD, MOC))
    world.caller = lambda: ARN
    world.faults = Faults(events={1: ForeignOrder(GLD, gates.d(7))})
    world.restart()
    world.broker().positions()
    result = closed(world)
    assert result.halt is not None
    (seq,) = [r["seq"] for r in world.rows() if r["body"]["kind"] == "unmatched_order"]
    assert list(switch(world)) == [pull_name(seq)]
    assert [p["name"] for p in pulls(world)] == [pull_name(seq)]


def test_a_lookup_that_keeps_a_row_as_unmatched_pulls_the_switch_at_once() -> None:
    world = RecoverWorld(flat_prices(), caller=lambda: ARN)
    at = close_of(DAYS[1])
    one, _ = world.decide(at, world.orders(at, [(10, GLD), (-20, USO)]))
    world.faults = Faults(orders={one.client_order_id: OrderFault.LOSE_ANSWER})
    world.restart()
    world.send(one)
    journaled(world, ("intent", 2))
    world.faults = Faults()
    world.restart()
    world.prepare(close_of(DAYS[2]))
    answer = _other_row(world)
    result = world.attempt(world.stage(brokers=doctored(world, find_order=lambda *a: answer)))
    assert result.halt is not None and "differs in qty" in result.halt.reason
    (seq,) = [r["seq"] for r in world.rows() if r["body"]["kind"] == "unmatched_order"]
    assert list(switch(world)) == [pull_name(seq)]
    assert [p["name"] for p in pulls(world)] == [pull_name(seq)]


def test_the_close_runs_the_check_and_holds_nothing() -> None:
    made, _ = traded((5, GLD, MOC))
    made.caps_top = {ACCOUNT_SECTION: PINS}
    made.store.put(caps_key(ACCOUNT), caps_blob(made.caps, ACCOUNT, made.caps_top))
    rows = len(made.rows())
    answer = read(whitelist=(ENTRY,))
    made_stage = close_stage(
        made,
        brokers=doctored(made, settings=lambda cash, whitelist=True: answer),
        holds_settings=True,
    )
    result = made_stage(Item(made.at, CLOSE_STAGE), Waits())
    assert result.halt is not None and f"holds the entry {ENTRY}" in result.halt.reason
    assert result.halt.reason.startswith("after the close of ")
    assert result.header.format == 2
    assert "hold" not in [r["body"]["kind"] for r in made.rows()[rows:]]
    assert caps_key(ACCOUNT) in result.header.inputs


@pytest.mark.parametrize("paper", [True, False])
def test_the_close_skips_the_whitelist_only_where_papers_caps_say_so(paper: bool) -> None:
    made, _ = traded((5, GLD, MOC))
    pinned(made, **SKIPS)
    asks, brokers = asking(made)
    stage = close_stage(made, brokers=brokers, holds_settings=True, may_skip_whitelist=paper)
    result = stage(Item(made.at, CLOSE_STAGE), Waits())
    assert result.halt is None, result.halt
    assert asks == [not paper]
    assert caps_key(ACCOUNT) in result.header.inputs


def test_an_order_the_sync_thread_finds_the_platform_did_not_send_pulls_the_switch() -> None:
    """Between decisions the sync thread keeps an outside order as unmatched and pulls at once."""
    from tests.test_sync_thread import DECIDED, sync
    from tests.test_sync_thread import world as sent

    made = sent(order='[execution]\norder = "market_on_close"\n')
    made.caller = lambda: ARN
    made.faults = Faults(events={1: ForeignOrder(GLD, gates.d(7))})
    made.restart()
    made.broker().positions()
    made.clock.at = DECIDED + timedelta(seconds=60)
    told = sync(made)()
    (seq,) = [r["seq"] for r in made.rows() if r["body"]["kind"] == "unmatched_order"]
    assert "the account is held" in told
    assert list(switch(made)) == [pull_name(seq)]
    assert [p["name"] for p in pulls(made)] == [pull_name(seq)]


def owing() -> tuple[RecoverWorld, str]:
    """An unmatched fill whose pull failed, so it is still owed, with the store answering again."""
    made, stage = unmatched()
    key = kill_switch_key(ACCOUNT)

    def refuse(number: int, op: str, at: str) -> None:
        if op == "create" and at == key:
            raise StoreError(key, "503 SlowDown")

    made.store.before = refuse
    made.attempt(stage)
    made.store.before = lambda number, op, at: None
    (seq,) = [r["seq"] for r in made.rows() if r["body"]["kind"] == "unmatched_fill"]
    assert key not in made.store.blobs and pulls(made) == []
    made.restart()
    return made, pull_name(seq)


@pytest.mark.parametrize("first", [True, False])
def test_a_halted_start_makes_a_pull_still_owed_before_its_lookups(first) -> None:
    """No recover or sync pass follows a halted start, so its start makes the pull."""
    import threading

    from ithildinruntime.runtime.execution_worker import _run_start

    made, name = owing()
    looked: list[bool] = []

    class Loop:
        def wait_started(self, timeout: float | None = None) -> bool:
            return True

    def start(ending, wait) -> tuple[str, ...]:
        looked.append(kill_switch_key(ACCOUNT) in made.store.blobs)
        return ()

    _run_start(start, made.account, "step", Loop(), threading.Event(), first)  # type: ignore[arg-type]
    assert looked == [first]
    assert [p["name"] for p in pulls(made)] == ([name] if first else [])


def test_a_halted_start_whose_journal_cannot_be_read_goes_on_to_its_lookups(capsys) -> None:
    import threading

    from ithildinruntime.runtime.execution_worker import _run_start

    made, _ = owing()
    made.store.before = lambda number, op, at: (_ for _ in ()).throw(StoreError(at, "503"))
    looked: list[bool] = []

    class Loop:
        def wait_started(self, timeout: float | None = None) -> bool:
            return True

    def start(ending, wait) -> tuple[str, ...]:
        looked.append(True)
        return ()

    _run_start(start, made.account, "step", Loop(), threading.Event(), True)  # type: ignore[arg-type]
    assert looked == [True]
    assert "execution made no pull still owed" in capsys.readouterr().err


def test_a_halted_start_whose_pull_does_not_land_writes_its_words_and_goes_on(capsys) -> None:
    """No halt follows to carry the words, and the page may not have been sent."""
    import threading

    from ithildinruntime.runtime.execution_worker import _run_start

    made, name = owing()
    key = kill_switch_key(ACCOUNT)

    def refuse(number: int, op: str, at: str) -> None:
        if op == "create" and at == key:
            raise StoreError(key, "503 SlowDown")

    made.store.before = refuse
    looked: list[bool] = []

    class Loop:
        def wait_started(self, timeout: float | None = None) -> bool:
            return True

    def start(ending, wait) -> tuple[str, ...]:
        looked.append(True)
        return ()

    _run_start(start, made.account, "step", Loop(), threading.Event(), True)  # type: ignore[arg-type]
    assert looked == [True] and pulls(made) == []
    told = capsys.readouterr().err
    assert "execution made no pull still owed" in told and name in told


def test_a_halted_start_whose_pull_raises_goes_on_to_its_lookups(capsys, monkeypatch) -> None:
    import threading

    from ithildinruntime.runtime.execution_worker import _run_start

    made, _ = owing()

    def broken(view, report) -> str:
        raise RuntimeError("a bug in the pull")

    monkeypatch.setattr(made.account, "pull_owed", broken)
    looked: list[bool] = []

    class Loop:
        def wait_started(self, timeout: float | None = None) -> bool:
            return True

    def start(ending, wait) -> tuple[str, ...]:
        looked.append(True)
        return ()

    before = len(made.alarms.alarms)
    _run_start(start, made.account, "step", Loop(), threading.Event(), True)  # type: ignore[arg-type]
    assert looked == [True]
    assert "| RuntimeError: a bug in the pull" in capsys.readouterr().err
    (alarm,) = made.alarms.alarms[before:]
    assert alarm.reason == pull_fault_page("the pull raised RuntimeError, with the traceback")
    assert alarm.cause.startswith("execution.start-fault:outside-pull")


def test_a_halted_start_whose_journal_store_is_down_sends_no_page_of_its_own(
    capsys, monkeypatch
) -> None:
    import threading

    from ithildinruntime.core import Outage
    from ithildinruntime.runtime.execution_worker import _run_start

    made, _ = owing()

    def down(report) -> None:
        raise Outage("the journal could not be read: 503")

    monkeypatch.setattr(made.account, "view", down)

    class Loop:
        def wait_started(self, timeout: float | None = None) -> bool:
            return True

    before = len(made.alarms.alarms)
    _run_start(None, made.account, "step", Loop(), threading.Event(), True)  # type: ignore[arg-type]
    assert made.alarms.alarms[before:] == []
    assert (
        "execution made no pull still owed: the journal could not be read"
        in capsys.readouterr().err
    )


def test_a_halted_start_whose_account_can_send_no_page_still_goes_on_to_its_lookups(
    capsys, monkeypatch
) -> None:
    import threading

    from ithildinruntime.runtime.execution_worker import _run_start

    made, _ = owing()

    def no_journal(*args: object) -> None:
        raise Halt("the account 'x' is no alias a journal is kept under")

    monkeypatch.setattr(made.account, "view", no_journal)
    monkeypatch.setattr(made.account, "alarm", no_journal)
    looked: list[bool] = []

    class Loop:
        def wait_started(self, timeout: float | None = None) -> bool:
            return True

    def start(ending, wait) -> tuple[str, ...]:
        looked.append(True)
        return ()

    _run_start(start, made.account, "step", Loop(), threading.Event(), True)  # type: ignore[arg-type]
    assert looked == [True]
    assert "no alias a journal is kept under" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("fault", "why"),
    [
        (Halt("the kind x, which the book does not read"), "the pull halted, with the reason"),
        (RuntimeError("a bug in the read"), "the pull raised RuntimeError, with the traceback"),
        (Outage("the journal could not be read: 503"), ""),
    ],
)
def test_a_halted_start_whose_journal_writes_fail_still_pages_and_looks_up(
    monkeypatch, fault: Exception, why: str
) -> None:
    import sys
    import threading

    from ithildinruntime.runtime.execution_worker import _run_start

    made, _ = owing()

    def halted(report) -> None:
        raise fault

    class Broken:
        def write(self, words: str) -> int:
            raise BrokenPipeError("the host's journal is restarting")

    monkeypatch.setattr(made.account, "view", halted)
    monkeypatch.setattr(sys, "stderr", Broken())

    class Loop:
        def wait_started(self, timeout: float | None = None) -> bool:
            return True

    def start(ending, wait) -> tuple[str, ...]:
        raise RuntimeError("a bug in the lookups")

    before = len(made.alarms.alarms)
    _run_start(start, made.account, "step", Loop(), threading.Event(), True)  # type: ignore[arg-type]
    *pulled, looked_up = made.alarms.alarms[before:]
    # A store that stopped answering has paged already, so its pull sends no page.
    assert [alarm.reason for alarm in pulled] == ([pull_fault_page(why)] if why else [])
    assert "the start raised RuntimeError" in looked_up.reason


def pull_fault_page(why: str) -> str:
    """The whole page a halted start sends where its pull still owed did not run."""
    return (
        f"account {ACCOUNT}: execution did not make each pull of the kill switch still owed for "
        "an order or fill "
        f"the platform did not send, since {why} in the host's journal, under execution's "
        f"unit. Run `ithildin status --account {ACCOUNT}`. Each such entry pulls the switch "
        "under its own name, `outside-<n>`, and where no `kill switch entry outside-<n>` line "
        f"stands, run `ithildin switch pull --account {ACCOUNT} --name outside-<n>`. Where "
        f"`ithildin status` cannot read the journal, run `ithildin switch pull --account "
        f"{ACCOUNT} --name outside-unread`, and clear it once each entry's own pull stands. "
        "The owner's step: step"
    )


def test_a_halted_start_whose_journal_halts_pages_and_goes_on_to_its_lookups(
    capsys, monkeypatch
) -> None:
    import threading

    from ithildinruntime.runtime.execution_worker import _run_start

    made, _ = owing()

    def halted(report) -> None:
        raise Halt("the kind x, which the book does not read")

    monkeypatch.setattr(made.account, "view", halted)
    looked: list[bool] = []

    class Loop:
        def wait_started(self, timeout: float | None = None) -> bool:
            return True

    def start(ending, wait) -> tuple[str, ...]:
        looked.append(True)
        return ("a lookup failed",)

    before = len(made.alarms.alarms)
    _run_start(start, made.account, "step", Loop(), threading.Event(), True)  # type: ignore[arg-type]
    assert looked == [True] and pulls(made) == []
    assert "the book does not read" in capsys.readouterr().err
    pulled, looked_up = made.alarms.alarms[before:]
    assert pulled.reason == pull_fault_page("the pull halted, with the reason")
    assert "the book does not read" not in pulled.reason
    assert pulled.cause != looked_up.cause and looked_up.cause.startswith("execution.start-fault")


def refusing(made: RecoverWorld):
    """A broker that refuses every read, so no read below the opening pull makes it again."""

    def fails(*args: object) -> None:
        raise BrokerUnavailable("account", TimeoutError())

    return doctored(made, account=fails, positions=fails, fills=fails, open_orders=fails)


def test_recover_makes_a_pull_still_owed_before_it_reads_the_broker() -> None:
    made, name = owing()
    result = made.attempt(made.stage(brokers=refusing(made)))
    assert result.halt is not None
    assert [p["name"] for p in pulls(made)] == [name]


def refused_create(made: RecoverWorld) -> None:
    """Refuse the create of the kill switch, so each pull still owed does not land."""
    key = kill_switch_key(ACCOUNT)

    def refuse(number: int, op: str, at: str) -> None:
        if op == "create" and at == key:
            raise StoreError(key, "503 SlowDown")

    made.store.before = refuse


def test_recovers_own_pull_joins_its_words_to_a_broker_read_that_halts() -> None:
    """A broker read that halts before its own pull still gives the pull by hand."""
    made, name = owing()
    refused_create(made)
    result = made.attempt(made.stage(brokers=refusing(made)))
    assert result.halt is not None
    assert f"the pull under {name}" in result.halt.reason, result.halt.reason
    assert result.halt.reason.count(f"the pull under {name}") == 1, result.halt.reason


def test_recovers_halt_that_already_gives_the_pull_by_hand_gives_it_once() -> None:
    """Recover's halt gives the pull by hand exactly once."""
    made, name = owing()
    refused_create(made)
    result = made.attempt(made.stage())
    assert result.halt is not None
    assert result.halt.reason.count(f"the pull under {name}") == 1, result.halt.reason


def test_a_halt_that_already_gives_a_pulls_words_gains_no_second_copy() -> None:
    from ithildinruntime.execution.account import joined

    halt = Halt("the read halted. Pull it by hand")
    joined(halt, ". Pull it by hand")
    assert halt.reason == "the read halted. Pull it by hand"
    joined(halt, ". Pull it by hand. The alarm could not be sent: RuntimeError")
    assert halt.reason == "the read halted. Pull it by hand"
    joined(halt, ". Pull outside-3 by hand")
    assert halt.reason == "the read halted. Pull it by hand. Pull outside-3 by hand"
    assert str(halt) == halt.reason


def test_a_halt_gains_the_words_of_one_more_pull_whole() -> None:
    from ithildinruntime.execution.account import joined

    seven, nine = ". Pull outside-7 by hand", ". Pull outside-9 by hand"
    unsent = ". The alarm could not be sent: RuntimeError"
    two = Halt(f"the read halted{seven}")
    joined(two, f"{seven}{unsent}{nine}{unsent}")
    assert two.reason == f"the read halted{seven}{seven}{unsent}{nine}{unsent}"


def test_a_halt_whose_page_failed_gains_no_copy_of_the_same_pulls_sent_later() -> None:
    from ithildinruntime.execution.account import joined

    seven, nine = ". Pull outside-7 by hand", ". Pull outside-9 by hand"
    unsent = ". The alarm could not be sent: RuntimeError"
    said = f"the read halted{seven}{unsent}{nine}"
    two = Halt(said)
    joined(two, f"{seven}{nine}")
    assert two.reason == said


def refused_once(made: RecoverWorld) -> list[bool]:
    """Refuse the first create of the kill switch only, so a later pull lands."""
    key = kill_switch_key(ACCOUNT)
    refused = [False]

    def once(number: int, op: str, at: str) -> None:
        if op == "create" and at == key and not refused[0]:
            refused[0] = True
            raise StoreError(key, "503 SlowDown")

    made.store.before = once
    return refused


def down_after_the_create(made: RecoverWorld) -> None:
    """Refuse the create of the kill switch, and every journal call after it."""
    key = kill_switch_key(ACCOUNT)
    tried = [False]

    def down(number: int, op: str, at: str) -> None:
        if op == "create" and at == key:
            tried[0] = True
            raise StoreError(key, "503 SlowDown")
        if tried[0] and at.startswith("journal/"):
            raise StoreUnavailable(at, "503 SlowDown")

    made.store.before = down


def the_close(made: RecoverWorld, brokers: object = None) -> object:
    from ithildinruntime.runtime.loop import Item

    built = close_stage(made) if brokers is None else close_stage(made, brokers=brokers)
    return built(Item(made.at, CLOSE_STAGE), Waits())


def test_the_closes_halt_drops_the_words_of_a_pull_that_landed_since() -> None:
    made, name = owing()
    refused = refused_once(made)
    result = the_close(made, refusing(made))
    assert refused[0] and kill_switch_key(ACCOUNT) in made.store.blobs
    assert result.halt is not None
    assert "the pull under" not in result.halt.reason, result.halt.reason


def test_the_closes_halt_keeps_the_pulls_words_where_the_journal_cannot_be_read_again() -> None:
    made, name = owing()
    down_after_the_create(made)
    result = the_close(made)
    assert kill_switch_key(ACCOUNT) not in made.store.blobs
    assert result.halt is not None
    assert result.halt.reason.count(f"the pull under {name}") == 1, result.halt.reason


def test_recovers_halt_drops_the_words_of_a_pull_that_landed_since() -> None:
    """The opening pull did not land, a later one did, and the halt asks no pull by hand."""
    made, name = owing()
    key = kill_switch_key(ACCOUNT)
    refused = [False]

    def once(number: int, op: str, at: str) -> None:
        if op == "create" and at == key and not refused[0]:
            refused[0] = True
            raise StoreError(key, "503 SlowDown")

    made.store.before = once
    result = made.attempt(made.stage(brokers=refusing(made)))
    assert refused[0] and key in made.store.blobs
    assert result.halt is not None
    assert "the pull under" not in result.halt.reason, result.halt.reason


def test_recovers_halt_keeps_the_pulls_words_where_the_journal_cannot_be_read_again() -> None:
    made, name = owing()
    key = kill_switch_key(ACCOUNT)
    tried = [False]

    def down(number: int, op: str, at: str) -> None:
        if op == "create" and at == key:
            tried[0] = True
            raise StoreError(key, "503 SlowDown")
        if tried[0] and at.startswith("journal/"):
            raise StoreUnavailable(at, "503 SlowDown")

    made.store.before = down
    result = made.attempt(made.stage())
    assert key not in made.store.blobs
    assert result.halt is not None
    assert result.halt.reason.count(f"the pull under {name}") == 1, result.halt.reason


@pytest.mark.parametrize("brokers", ["none", "refusing"])
def test_the_closes_pull_joins_its_words_to_the_closes_halt(brokers: str) -> None:
    from ithildinruntime.runtime.loop import Item
    from tests.test_close import stage as close_stage

    made, name = owing()
    refused_create(made)
    built = Halt("no broker is built on shadow") if brokers == "none" else refusing(made)
    result = close_stage(made, brokers=built)(Item(made.at, CLOSE_STAGE), Waits())
    assert result.halt is not None
    assert f"the pull under {name}" in result.halt.reason, result.halt.reason


def test_a_pull_whose_entry_is_not_journaled_before_recovers_halt_joins_that_halt() -> None:
    """The switch stands, its entry's write fails, and recover's halt says so."""
    made, name = owing()
    made.store.refuse(("create", f"journal/{ACCOUNT}/"))
    result = made.attempt(made.stage(brokers=Halt("no broker is built on shadow")))
    assert kill_switch_key(ACCOUNT) in made.store.blobs
    assert result.halt is not None
    assert result.halt.reason.startswith("no broker is built on shadow. "), result.halt.reason
    assert "may not be journaled" in result.halt.reason, result.halt.reason


def test_a_pull_whose_entry_is_not_journaled_before_the_closes_halt_joins_that_halt() -> None:
    from ithildinruntime.runtime.loop import Item
    from tests.test_close import stage as close_stage

    made, name = owing()
    made.store.refuse(("create", f"journal/{ACCOUNT}/"))
    built = close_stage(made, brokers=Halt("no broker is built on shadow"))
    result = built(Item(made.at, CLOSE_STAGE), Waits())
    assert kill_switch_key(ACCOUNT) in made.store.blobs
    assert result.halt is not None
    assert result.halt.reason.startswith("no broker is built on shadow. "), result.halt.reason
    assert "may not be journaled" in result.halt.reason, result.halt.reason
    assert str(result.halt.reason) == result.halt.reason


def test_a_pull_page_that_could_not_be_sent_is_sent_at_the_next_read() -> None:
    """A page counts as said once it was sent, so a halt no page reaches still leaves one."""
    made, name = owing()
    refused_create(made)
    stage = made.stage(brokers=Halt("no broker is built on shadow"))
    made.alarms.error = RuntimeError("the channel is down")
    made.attempt(stage)
    tried = [r for r in made.alarms.sent if f"the pull under {name}" in r]
    made.alarms.error = None
    made.attempt(stage)
    sent = [r for r in made.alarms.sent if f"the pull under {name}" in r]
    assert len(sent) == len(tried) + 1, (tried, sent)
    made.attempt(stage)
    assert [r for r in made.alarms.sent if f"the pull under {name}" in r] == sent


def test_recover_that_halts_on_datas_result_still_makes_a_pull_still_owed() -> None:
    """A missing input halts recover, and the pull a crash left is made before that halt."""
    from tests.test_recover import DATA_STAGE, DEPLOYMENT

    made, name = owing()
    made.store.drop(result_key(DEPLOYMENT, made.run, made.at, DATA_STAGE))
    result = made.attempt(made.stage())
    assert result.halt is not None and "data/result.json is not stored" in result.halt.reason
    assert [p["name"] for p in pulls(made)] == [name]


def test_recover_with_no_broker_still_makes_a_pull_still_owed() -> None:
    made, name = owing()
    result = made.attempt(made.stage(brokers=Halt("no broker is built on shadow")))
    assert result.halt is not None and result.halt.reason == "no broker is built on shadow"
    assert [p["name"] for p in pulls(made)] == [name]


def test_a_pull_that_fails_before_recovers_halt_joins_its_words_to_that_halt() -> None:
    """The halt carries the pull by hand, since the pull's own page may not be sent."""
    made, name = owing()
    key = kill_switch_key(ACCOUNT)

    def refuse(number: int, op: str, at: str) -> None:
        if op == "create" and at == key:
            raise StoreError(key, "503 SlowDown")

    made.store.before = refuse
    result = made.attempt(made.stage(brokers=Halt("no broker is built on shadow")))
    assert result.halt is not None
    assert result.halt.reason.startswith("no broker is built on shadow. "), result.halt.reason
    assert f"the pull under {name}" in result.halt.reason, result.halt.reason
    assert pulls(made) == []


@pytest.mark.parametrize("step", ["settle", "breakers"])
def test_recover_that_halts_on_its_settle_or_a_breaker_still_makes_a_pull_still_owed(
    step: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    made, name = owing()

    def halting(*args: object, **kwargs: object) -> None:
        raise Halt(f"the {step} halted")

    monkeypatch.setattr(Account, step, halting)
    result = made.attempt(made.stage())
    assert result.halt is not None and result.halt.reason == f"the {step} halted"
    assert [p["name"] for p in pulls(made)] == [name]


def test_the_close_that_halts_on_its_settle_still_makes_a_pull_still_owed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ithildinruntime.runtime.loop import Item
    from tests.test_close import stage as close_stage

    made, name = owing()
    made_stage = close_stage(made)

    def halting(*args: object, **kwargs: object) -> None:
        raise Halt("the settle halted")

    monkeypatch.setattr(Account, "settle", halting)
    result = made_stage(Item(made.at, CLOSE_STAGE), Waits())
    assert result.halt is not None and result.halt.reason.startswith("the settle halted. ")
    assert [p["name"] for p in pulls(made)] == [name]


def test_the_pull_before_a_halt_reads_the_journal_again_after_one_error() -> None:
    """One error on the journal's read does not leave the pull to the next session."""
    made, name = owing()
    failed = [False]

    def once(number: int, op: str, at: str) -> None:
        if op == "list" and at.startswith(f"journal/{ACCOUNT}/") and not failed[0]:
            failed[0] = True
            raise StoreUnavailable(at, "503 SlowDown")

    made.store.before = once
    result = made.attempt(made.stage(brokers=Halt("no broker is built on shadow")))
    assert failed[0] and result.halt is not None
    assert [p["name"] for p in pulls(made)] == [name]
    assert not [a for a in made.alarms.sent if "journal could not be read" in a]


def test_the_pull_before_a_halt_pages_nothing_where_the_journal_cannot_be_read() -> None:
    """The pull before a halt reads the journal with no page, so a store that is down pages once."""
    made, stage = unmatched()
    made.store.refuse(("list", f"journal/{ACCOUNT}/"))
    result = made.attempt(made.stage(brokers=Halt("no broker is built on shadow")))
    assert result.halt is not None and result.halt.reason == "no broker is built on shadow"
    assert not [a for a in made.alarms.sent if "journal could not be read" in a]


def test_the_close_with_no_broker_still_makes_a_pull_still_owed() -> None:
    made, name = owing()
    made_stage = close_stage(made, brokers=Halt("no broker is built on shadow"))
    made_stage(Item(made.at, CLOSE_STAGE), Waits())
    assert [p["name"] for p in pulls(made)] == [name]


def test_the_close_makes_a_pull_still_owed_before_it_reads_the_broker() -> None:
    from ithildinruntime.runtime.loop import Item
    from tests.test_close import stage as close_stage

    made, name = owing()
    made_stage = close_stage(made, brokers=refusing(made))
    made_stage(Item(made.at, CLOSE_STAGE), Waits())
    assert [p["name"] for p in pulls(made)] == [name]
