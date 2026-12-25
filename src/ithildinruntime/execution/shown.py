"""Whether a stored read of the broker shows an order, which settle asks before it gives one up.

An order in doubt that a whole list omits is given up as lost. A list can omit
an order the broker had, so no list gives one up once any stored read has shown
it. The journal names each stored read through a `read` or a `takeover` entry,
so `View.broker_reads` gives the files to read back and `shows` answers for one
of them. docs/architecture/06-runtime.md's `#### An order the broker once showed
is never given up` carries the reasoning, and the reads that leave no file.

A file shows the order where the broker's answer holds the order's client order
id anywhere, its rows and its pages alike. So a row an adapter could not read,
and left out of a read it still gave, counts through its page. A fill counts
only where it carries that id, which Alpaca's fills do not. A lookup of the
order itself also shows it where the list found any row for it, or where it
holds an answer by the broker's id, which settle asks for only on a row. Such a
row may name no order at all.
"""

from __future__ import annotations

from collections.abc import Callable

from ithildinruntime.core import (
    AccountRead,
    CodecError,
    OrderLookup,
    OrdersRead,
    decode,
    decode_output,
    encode,
)

from .lease import TakeoverRead

__all__ = ["shows"]


def _file(kind: type) -> Callable[[bytes], tuple]:
    return lambda data: decode_output(data, kind).entries


# Each way a read of the broker is stored: a stage's output file, and the one bare record a
# contract-suite run's lookup and a takeover's list are stored as.
_SHAPES: tuple[Callable[[bytes], tuple], ...] = (
    _file(OrdersRead),
    _file(AccountRead),
    _file(OrderLookup),
    lambda data: (decode(data, OrderLookup),),
    lambda data: (decode(data, TakeoverRead),),
)


def shows(data: bytes, name: str) -> bool:
    """Whether the stored read of the broker in `data` shows the order `name`.

    Bytes that are no stored read of the broker raise `CodecError`, and so does a
    read with a page that is not UTF-8, which nothing here searches.
    """
    for shape in _SHAPES:
        try:
            reads = shape(data)
        except CodecError:
            continue
        return any(_shows(read, name) for read in reads)
    raise CodecError("it holds no read of the broker")


def _shows(read: object, name: str) -> bool:
    said = read
    if isinstance(read, OrderLookup):
        if read.client_order_id == name and (read.found is None or read.found.rows):
            return True
        # The id the lookup asked about is the platform's own word, so the answer alone counts.
        said = read.answer if read.found is None else read.found
    # The codec keeps a UTF-8 page's text as it came, so an id in a page is found in the encoding.
    data = encode(said)
    if name.encode() in data:
        return True
    if b'"encoding":"base64"' in data:
        raise CodecError("a page of it is not UTF-8, so nobody can say whether it shows the order")
    return False
