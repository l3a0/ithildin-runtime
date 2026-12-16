"""The session account check: the broker account's settings against what the caps blob pins.

A stolen broker key can move value out of the account by a withdrawal or by
trading. docs/design.md's `## Decisions` entry of 2026-11-02 on the live broker
keeps crypto off the account and no withdrawal address on its whitelist, and
asks a read-only check to prove both at each session's start and end. Recover
runs it at every decision, after its read of the broker, and the read after the
close runs it once the session has closed. It works in four steps.

1. **It reads** the account's settings through `OrderPath.settings`, beside the
   cash read the stage already stored, so it asks the broker twice: for the
   configuration and for the whitelisted withdrawal addresses. Where the pins
   of step 3 say the whitelist is not read, it asks for the configuration
   alone, and the capture shows that no whitelist came. The crypto
   status comes from the account page the cash came from. A read that fails
   halts the decision as any failed read of the broker does.
2. **It stores the read** as the stage's `settings.json` capture before
   anything in it is judged. Only execution's and monitoring's roles may read
   that key, because the pages hold the account's own values. A second
   attempt at one decision judges the first attempt's capture and its own read.
3. **It reads the pins** from the caps blob's `broker_account` section,
   through `core.parse_account_pins`, before it asks the broker, because they
   say whether the whitelist is read. The capture's header does not name the
   caps, so a resumed attempt's capture has the same header. Caps that are
   missing or cannot be read, or that skip the whitelist where they need a
   release blob as live's do, halt the decision before the broker is asked.
   Where an earlier attempt at the decision already stored the stage's caps
   file, which it writes only once its settings passed, the caps that judged
   them are the stored ones, whatever the blob holds now. That attempt's
   capture stands as judged, and this attempt's own read passes only where it
   equals the capture, so a resumed recover never judges by caps it did not
   store. It asks for the whitelist where that capture holds one.
4. **It judges the read against the pins.** Only a read that matches every pin
   passes, and each of six differences halts:
    1. a setting differs from its pin;
    2. the answer holds a setting the section does not pin;
    3. a pinned setting is missing from the answer;
    4. the crypto status is outside the set the section states;
    5. the whitelist holds any entry, is not a list, or was not read where the
       caps do not say so;
    6. the broker answers no configuration where its kind can hold one, or the
       caps pin none where it reports one.

Whether the broker can hold a configuration is the deployment's broker kind,
which the worker hands each stage, never what an answer holds. The simulated
broker holds none, and shadow's caps pin none.

What a person reads names a setting or a whitelist entry's id, and never a
value, a withdrawal address or the account's number, which stay in the stored
pages. A setting the caps do not pin is named only where Alpaca documents the
name, and a whitelist entry only where its id is a UUID. Any other is named by
its place among the answer's names in sorted order, which is the order the
stored read keeps them in.
"""

from __future__ import annotations

import re

from ithildinruntime.core import (
    SETTINGS_OUTPUT,
    AccountPins,
    AccountSettings,
    BrokerUnavailable,
    CashRead,
    Halt,
    StageDecision,
    caps_key,
    parse_account_pins,
)

from .order_path import OrderPath

__all__ = ["checked_settings", "settings_differences"]


def checked_settings(
    path: OrderPath,
    decision: StageDecision,
    cash: CashRead,
    *,
    account: str,
    holds_settings: bool,
    judged: bool = False,
) -> str | None:
    """Read and store the account's settings, then judge them, giving why they fail or `None`.

    `cash` is the stage's own stored read of the account, whose page holds the
    crypto status. `holds_settings` says whether the deployment's broker can
    hold a configuration. `judged` says an earlier attempt at the decision
    stored the caps file that follows a pass. The caller decides what a
    failure halts and holds.
    """
    pins = caps = None
    if judged:
        first = decision.own(SETTINGS_OUTPUT, AccountSettings)
        whitelist = first is None or not first.entry.whitelist_unread
    else:
        caps, data = decision.unnamed(caps_key(account))
        try:
            pins = parse_account_pins(data, account)
        except Halt:
            decision.names(caps)
            raise
        whitelist = pins is None or pins.whitelist_read
    try:
        made = path.settings(cash, whitelist=whitelist)
    except BrokerUnavailable as error:
        if caps is not None:
            decision.names(caps)
        raise Halt(f"{error}") from None
    capture = decision.capture(SETTINGS_OUTPUT, AccountSettings, made, _explained)
    if judged:
        if _same(capture.entry, made):
            return None
        later = "" if capture.later is None else f", and {capture.later.key} holds the later"
        return (
            f"the broker account {account}'s settings changed between two attempts at one "
            f"decision, after the caps that judged the first, as {capture.ref.key} holds it, "
            f"were stored{later}"
        )
    if caps is not None:
        decision.names(caps)
    found = settings_differences(pins, capture.entry, holds_settings=holds_settings)
    if capture.entry != made:
        # The later read is stored apart, and its page names it, so its lines say they are its.
        later = settings_differences(pins, made, holds_settings=holds_settings)
        found += [f"in a later read, {one}" for one in later if one not in found]
    if not found:
        return None
    said = "; ".join(dict.fromkeys(found))
    later = capture.later
    also = (
        f', and the lines that start "in a later read" as {later.key} holds it'
        if later is not None and any(one.startswith("in a later read, ") for one in found)
        else ""
    )
    return (
        f"the broker account {account}'s settings differ from what the caps blob pins, as "
        f"{capture.ref.key} holds them{also}: {said}"
    )


def settings_differences(
    pins: AccountPins | None, read: AccountSettings, *, holds_settings: bool
) -> list[str]:
    """Each way `read` differs from `pins`, by the module's six cases, in their order."""
    found: list[str] = []
    configuration = read.configuration
    if not holds_settings:
        if pins is not None:
            found.append("the caps pin a configuration, which this deployment's broker cannot hold")
        if configuration is not None:
            found.append("the broker answered a configuration, which its kind cannot hold")
        if read.crypto is not None:
            found.append("the broker answered a crypto status, which its kind cannot hold")
        found += _whitelist(read.whitelist)
        return found
    if pins is None:
        found.append("the caps pin no configuration, where the account's broker reports one")
    if configuration is None:
        found.append("the broker answered no configuration, where its kind holds one")
    if pins is not None and configuration is not None:
        found += [
            f"the setting {name} differs from its pin"
            for name in sorted(set(pins.configuration) & set(configuration))
            if pins.configuration[name] != configuration[name]
        ]
        # By name order, which is the order `settings.json` stores them in, so a place reads the
        # same in a fresh read and in one read back.
        held = sorted(configuration)
        found += [
            f"the setting {_shown(name, held)} is not pinned"
            for name in held
            if name not in pins.configuration
        ]
        found += [
            f"the pinned setting {name} is missing from the answer"
            for name in sorted(set(pins.configuration) - set(configuration))
        ]
    if pins is not None and (read.crypto is None or read.crypto not in pins.crypto):
        found.append("the crypto status is outside the set the caps pin")
    if read.whitelist_unread:
        if pins is None or pins.whitelist_read:
            found.append("the whitelist of withdrawal addresses was not read")
    else:
        found += _whitelist(read.whitelist)
    return found


def _same(first: AccountSettings, second: AccountSettings) -> bool:
    """Whether two reads hold the same settings, whenever their pages arrived."""
    return (first.crypto, first.configuration, first.whitelist) == (
        second.crypto,
        second.configuration,
        second.whitelist,
    )


# The setting names a halt may show: the eight Alpaca's reference for the account's configuration
# lists, read on 2026-12-10 at https://docs.alpaca.markets/reference/getaccountconfig-1. A pinned
# name is the owner's own and is shown too. Any other is text the broker made up, which could hold
# an account number or a lower case address, so it is shown by its place alone.
_DOCUMENTED = frozenset(
    {
        "disable_overnight_trading",
        "fractional_trading",
        "max_margin_multiplier",
        "max_options_trading_level",
        "no_shorting",
        "ptp_no_exception_entry",
        "suspend_trade",
        "trade_confirm_email",
    }
)
# A whitelist id a halt may show: Alpaca gives each entry a UUID, and an address is never one.
_UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


def _shown(name: str, held: list[str]) -> str:
    """A setting the broker named, as a halt may show it: its name, or its place in `held`."""
    if name in _DOCUMENTED:
        return name
    return f"{held.index(name) + 1} of {len(held)} by name order, whose name is not shown,"


def _whitelist(whitelist: tuple[str, ...] | None) -> list[str]:
    """A whitelist that is not a list, and each entry it holds, by its id where that is a UUID."""
    if whitelist is None:
        return ["the whitelist of withdrawal addresses is not a list"]
    return [
        f"the whitelist holds the entry {entry}"
        if _UUID.fullmatch(entry)
        else f"the whitelist holds entry {n} of {len(whitelist)}, whose id is not shown"
        for n, entry in enumerate(whitelist, start=1)
    ]


def _explained(first: AccountSettings, later: AccountSettings) -> str:
    """What differs between two captures of one decision's settings, naming no value."""
    named = [
        name
        for name, one, two in (
            ("the crypto status", first.crypto, later.crypto),
            ("the configuration", first.configuration, later.configuration),
            ("the whitelist", first.whitelist, later.whitelist),
        )
        if one != two
    ]
    if not named:
        return (
            "Only the pages' bytes or the times they came differ, as on a second attempt after "
            "a crash, or a standby's read after the claim's holder took past the handoff"
        )
    return f"These differ: {', '.join(named)}"
