"""Supervisor start records as a release before #744 wrote them, at format 1.

`core.SupervisorStart` gained `instance` and `launch` at format 2, and its
`encode` writes both, as null where unset. A release before #744 wrote neither
field, so a fixture that means a format 1 record writes these bytes, and each
reader of a start record is tested on the bytes shadow's and paper's stores
already hold.
"""

from __future__ import annotations

import json

from ithildinruntime.core import RUN_RECORD_FORMAT, SupervisorStart, encode


def format_one(start: SupervisorStart) -> bytes:
    """The canonical bytes of `start` at format 1, with no instance and no launch."""
    assert start.format == RUN_RECORD_FORMAT and start.instance is start.launch is None
    plain = json.loads(encode(start))
    del plain["instance"], plain["launch"]
    return json.dumps(plain, sort_keys=True, separators=(",", ":")).encode()
