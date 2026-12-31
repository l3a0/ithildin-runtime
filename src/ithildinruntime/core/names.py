"""The rules a name and a SHA-256 meet to become part of a key, and the names modules share.

`keys.py` builds every key from names such as a deployment, a stage or a
strategy, and from SHA-256 digests. `records.py` checks a header's strategy
names and hashes by the same rules, and cannot import `keys.py`, which
imports it. So the rules live here, once.

Data's stage, its snapshot and the sealed rows stored beside it are named here
because the stages that read them import no `data`. A worker that imported it
for two names would load marketlake's reader and pandas with it. The alpha
stage's two output files are named here too, because portfolio construction
reads the forecast and no worker module imports another. So are cost's
schedule, which it reads beside it, and the parts that begin an alpha and a
cost stage's name. So are the risk stage and its constraints, which portfolio
construction and execution read, execution's stages, recover's capture of the
broker and the three of its files risk and portfolio construction read, the
file the read after the close stores, and the portfolio stage and its two
files, which execution reads. So is monitoring's stage, which the supervisor
waits for. So are the daily interval a bar is filed under and the word a
price-kind field holds where its source states nothing, which data writes and
the gate reads.
"""

from __future__ import annotations

import re

__all__ = [
    "ACCOUNT_OUTPUT",
    "SETTINGS_OUTPUT",
    "RECOVER_SETTINGS_FORMAT",
    "AFTER_CLOSE_OUTPUT",
    "ALPHA_COMPONENT",
    "BOOK_OUTPUT",
    "CAPS_OUTPUT",
    "CLOSE_STAGE",
    "CONSTRAINTS_OUTPUT",
    "COST_COMPONENT",
    "DAILY",
    "DATA_STAGE",
    "EMITTED_OUTPUT",
    "FORECAST_OUTPUT",
    "HOLDINGS_OUTPUT",
    "MONITORING_STAGE",
    "PORTFOLIO_STAGE",
    "REPLAY_OUTPUT",
    "REPLAY_STAGE",
    "REPORT_OUTPUT",
    "REPORT_STAGE",
    "RECOVER_STAGE",
    "RISK_STAGE",
    "SCHEDULE_OUTPUT",
    "SEALED_OUTPUT",
    "SEND_STAGE",
    "SWITCH_STAGE",
    "SIGNALS_OUTPUT",
    "SIZING_OUTPUT",
    "SNAPSHOT_OUTPUT",
    "START_STAGE",
    "SYNC_STAGE",
    "SUITE",
    "SUITE_STAGE",
    "TARGET_OUTPUT",
    "UNJUDGED_STAGE",
    "UNSTATED",
    "VALUATION_OUTPUT",
    "is_broker_id",
    "is_name",
    "is_registration_name",
    "is_sha256",
    "is_unstated",
    "shows_instrument",
]

DATA_STAGE = "data"
SNAPSHOT_OUTPUT = "snapshot"
# The sealed rows of each quote a provisional snapshot used, beside the snapshot, which data's
# command stores after the seal and monitoring's comparison reads.
SEALED_OUTPUT = "sealed"
ALPHA_COMPONENT = "alpha"
FORECAST_OUTPUT = "forecast"
SIGNALS_OUTPUT = "signals"
COST_COMPONENT = "cost"
SCHEDULE_OUTPUT = "schedule"
RISK_STAGE = "risk"
CONSTRAINTS_OUTPUT = "constraints"
RECOVER_STAGE = "execution/recover"
SEND_STAGE = "execution/send"
# The read after the close, which the supervisor waits for before it stores the run's stop.
CLOSE_STAGE = "execution/close"
AFTER_CLOSE_OUTPUT = "after_close"
# What the kill switch's pass stores its broker reads under. It is no stage of the table.
SWITCH_STAGE = "execution/switch"
# What execution's start stores its lookups of an earlier session's unsettled orders under. It is
# no stage of the table either, and its own, so recover and the sync never read its lookups.
START_STAGE = "execution/start"
# What execution's sync thread stores its reads of the broker and its lookups under, between one
# decision's send result and the next decision. It is no stage of the table either, and its files
# begin with the pass's time, so the replay counts none of its lookups as a decision's own.
SYNC_STAGE = "execution/sync"
# What the journal names a stored read of the broker under where nothing judged it: a takeover's
# list that did not come whole, and a later attempt's read that says the account may have moved.
# It is no stage of the table, so nothing that picks a stage's own reads picks one of these, and
# no order such a read shows is given up as lost.
UNJUDGED_STAGE = "execution/unjudged"
# A contract-suite run's orders carry this word where a strategy's name goes, so no strategy may
# take it, and its records are stored under this stage of the session's run, where execution's
# role may write. docs/design.md's `### Orders the platform did not send` says why.
SUITE = "suite"
SUITE_STAGE = "execution/suite"
ACCOUNT_OUTPUT = "account"
# The account's settings, which recover and the read after the close store beside `account`.
SETTINGS_OUTPUT = "settings"
# The first format of recover's files whose decision reads the account's settings, which a
# replay reads to tell a decision from before #659's account check.
RECOVER_SETTINGS_FORMAT = 3
BOOK_OUTPUT = "book"
# Stored only where a strategy of the run reads its own holdings.
HOLDINGS_OUTPUT = "holdings"
VALUATION_OUTPUT = "valuation"
CAPS_OUTPUT = "caps"
PORTFOLIO_STAGE = "portfolio"
TARGET_OUTPUT = "target"
SIZING_OUTPUT = "sizing"
MONITORING_STAGE = "monitoring"
# The daily report, which monitoring writes once a session, after the read after the close.
REPORT_STAGE = "monitoring/report"
REPORT_OUTPUT = "report"
# The comparison of each session's orders with a replay of the same day, which monitoring writes
# once a session, after the send stage.
REPLAY_STAGE = "monitoring/replay"
REPLAY_OUTPUT = "replay"
# The orders each decision's replay emitted, which paper's comparison stores beside its judgement
# for a later release's replay of the session to compare with, as #918 says.
EMITTED_OUTPUT = "emitted"

DAILY = "1d"
UNSTATED = "unstated"

_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
# A registration's name is part of a storage key and of its file's name, so it holds no
# dot, which would let `x.end` name both a registration and the end of `x`.
_REGISTRATION = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
# The form of a broker's order or fill id the journal takes, which a halt may show.
_BROKER_ID = re.compile(r"[A-Za-z0-9:_-]{1,128}")
# The longest instrument a halt shows.
_INSTRUMENT_SHOWN = 80
_SHA256 = re.compile(r"[0-9a-f]{64}")


def is_name(value: object) -> bool:
    """Whether `value` can be part of a key.

    A name starts with a letter or a digit, goes on in letters, digits, `.`,
    `_` and `-`, and never holds `..`, so it cannot climb out of a folder.
    """
    return isinstance(value, str) and _NAME.fullmatch(value) is not None and ".." not in value


def is_broker_id(value: object) -> bool:
    """Whether `value` is a broker's order or fill id in a form the journal takes.

    A halt and an alarm show an id of this form and no other text of a broker's.
    """
    return isinstance(value, str) and _BROKER_ID.fullmatch(value) is not None


def shows_instrument(value: object) -> bool:
    """Whether a halt may show `value` as an instrument: a name, and no longer than 80."""
    return is_name(value) and len(str(value)) <= _INSTRUMENT_SHOWN


def is_registration_name(value: object) -> bool:
    """Whether `value` can name a registration: lower case letters, digits, `_` and `-`."""
    return isinstance(value, str) and _REGISTRATION.fullmatch(value) is not None


def is_sha256(value: object) -> bool:
    """Whether `value` is a SHA-256 written as 64 lower case hex digits."""
    return isinstance(value, str) and _SHA256.fullmatch(value) is not None


def is_unstated(said: object) -> bool:
    """Whether a field holds no word, or the one that says its source states nothing."""
    return not isinstance(said, str) or said.strip() in ("", UNSTATED)
