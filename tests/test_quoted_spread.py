"""The command that works out a strategy's gap terms from recorded quotes, for #912.

Every price is made up. Each made-up session holds one width, or one reason a
decision would refuse it, so a hand calculation gives every figure.
"""

from __future__ import annotations

import hashlib
import io
from collections.abc import Mapping
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from ithildinruntime.adapters import FolderBucket
from ithildinruntime.core import STRATEGIES, Halt, load_strategies, parse_strategy
from ithildinruntime.cost import LinearCostModel
from ithildinruntime.data import load_master
from ithildinruntime.data.reference import QUOTE_SOURCE, QuoteKind, QuoteKindRow, QuoteKinds
from ithildinruntime.runtime import quoted_spread as qs
from tests.support import lake as lakes
from tests.support.quotes import quote
from tests.support.sealed import close_row, partition
from tests.support.segments import DAY, DAYS, GLD, TABLE, USO
from tests.test_data_source import Clock
from tests.test_quote_refusals import at, rows

FIRST = DAYS.index(DAY)
NARROW, WIDE, WIDER, REFUSED, OLD, UNSHARED = DAYS[FIRST : FIRST + 6]
(CHAN,) = load_strategies(STRATEGIES, ["chan_bollinger"])
MASTER = load_master()
KIND = QuoteKind("a bid and ask", "a sale", "consolidated", "shares", "Normal", "a close")
KINDS = QuoteKinds((QuoteKindRow(NARROW, QUOTE_SOURCE, NARROW, UNSHARED, KIND, "a test"),))


def d(text: str) -> Decimal:
    return Decimal(text)


# Half of each counted session's spread, as a share of its midpoint.
# - GLD: 0.01 and 0.03 on 100, and 0.16 on 200, so 0.0001, 0.0003 and 0.0008.
# - USO: 0.01 and 0.04 on 50, and 0.0225 on 25, so 0.0002, 0.0008 and 0.0009.
SIDES: Mapping[date, Mapping[str, tuple[float, float]]] = {
    NARROW: {"GLD": (99.99, 100.01), "USO": (49.99, 50.01)},
    WIDE: {"GLD": (99.97, 100.03), "USO": (49.96, 50.04)},
    WIDER: {"GLD": (199.84, 200.16), "USO": (24.9775, 25.0225)},
    # GLD alone is too wide. Its 0.48 on 100 is 0.0048, past the 0.002 the file writes.
    REFUSED: {"GLD": (99.76, 100.24), "USO": (49.99, 50.01)},
    # Refused for its age and for USO's width, so one session counts under two reasons.
    OLD: {"GLD": (99.99, 100.01), "USO": (49.88, 50.12)},
    UNSHARED: {"GLD": (99.99, 100.01), "USO": (49.99, 50.01)},
}


@pytest.fixture
def lake(built_lake: Path, tmp_path: Path) -> Path:
    small = lakes.copy_lake(built_lake, tmp_path / "small", kept=())
    for day, sides in SIDES.items():
        for t, (bid, ask) in sides.items():
            # Four minutes is past the file's 180 seconds, and no other session's newest is.
            backs = range(4, 31) if day == OLD else range(1, 31)
            if day == UNSHARED:
                # One leg's captures land on even minutes and the other's on odd ones.
                backs = range(1 if t == "GLD" else 2, 31, 2)
            made = rows(t, day, backs, bid=bid, ask=ask)
            if day == NARROW:
                # Stamped at close−20 and captured a second later, so a decision a minute later
                # would read this width, and one at close−20 cannot.
                made += rows(t, day, [0], bid=bid - 0.02, ask=ask + 0.02)
            partition(small, t, *made, close_row(t, TABLE.session(day).close), day=day)
    return small


def run(lake: Path, *args: str, last: date = UNSHARED) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    given = ["--lake", str(lake), "--strategy", "chan_bollinger"]
    given += ["--from", str(NARROW), "--through", str(last), *args]
    code = qs.main(given, kinds=KINDS, clock=Clock(), out=out, err=err)
    return code, out.getvalue(), err.getvalue()


def test_each_sessions_half_spread_is_the_hand_calculations(lake: Path, tmp_path: Path) -> None:
    found = qs.measure(
        FolderBucket(lake),
        tmp_path / "m",
        CHAN,
        NARROW,
        UNSHARED,
        clock=Clock(),
        master=MASTER,
        kinds=KINDS,
    )
    assert found.halves(GLD) == [d("0.0001"), d("0.0003"), d("0.0008")]
    assert found.halves(USO) == [d("0.0002"), d("0.0008"), d("0.0009")]
    assert found.refused == {
        REFUSED: {"too wide"},
        OLD: {"too old", "too wide"},
        UNSHARED: {"no capture every instrument shares"},
    }


# GLD's mean is 0.0012 ÷ 3 = 0.0004, where the median is 0.0003. The squares of 3, 1 and 4 add up
# to 26, so the variance is 13 and the standard error √(13 ÷ 3) = 2.0817, in ten-thousandths.
# USO's mean is 0.0019 ÷ 3 = 0.00063333, up to 0.00064, where the median is 0.0008. Its squares
# add up to 86 ÷ 3, so the variance is 43 ÷ 3 and the standard error √(43 ÷ 9) = 2.1858.
#
# A round trip of one leg pays the SEC's 0.0000206, twice the gap, and per share FINRA's 0.000195
# and twice the audit trail's 0.000031, so 0.000257 over the price.
# - GLD: 0.00000257 at 100 twice and 0.000001285 at 200 average 0.00000214, and
#   0.0000206 + 0.000052 + 0.00000214 = 0.00007474, which is 0.74 on 9,936 dollars.
# - USO: 0.00000514 at 50 twice and 0.00001028 at 25 average 0.00000685, and
#   0.0000206 + 0.00028 + 0.00000685 = 0.00030745, which is 3.05.
PRINTED = """\
## Half the quoted spread of chan_bollinger, {first} to {last}, exploratory

Half the quoted spread at close−20 is an assumed stand-in for the gap from the midpoint to a fill \
in the closing auction, which no fill has measured. 3 of 6 sessions are counted, those whose \
sealed quotes a decision under strategies/chan_bollinger.toml accepts. Sessions refused, by \
reason: no capture every instrument shares, 1; too old, 1; too wide, 2. The manifest's SHA-256 is \
`{manifest}`.

**Table:** Half the spread as a share of the midpoint, over the counted sessions, exploratory

| Instrument | Mean | Standard error | The term to write, rounded up |
| --- | --- | --- | --- |
| GLD | 0.0004000 | 0.0002082 | 0.00040 |
| USO | 0.0006333 | 0.0002186 | 0.00064 |

**Table:** What buying and selling 9936 dollars of one leg costs under the terms \
strategies/chan_bollinger.toml holds, averaged over the counted sessions, exploratory

| Instrument | Share of the dollars | Dollars |
| --- | --- | --- |
| GLD | 0.0000747 | 0.74 |
| USO | 0.0003075 | 3.05 |

A pair of these legs costs between the two, however its gross is split.
"""


def test_what_it_prints(lake: Path) -> None:
    """The whole output, so a price, a bid or an ask added to it fails here."""
    manifest = hashlib.sha256((lake / "manifest.jsonl").read_bytes()).hexdigest()
    printed = PRINTED.format(first=NARROW, last=UNSHARED, manifest=manifest)
    assert run(lake) == (0, printed, "")


def test_a_session_that_lacks_one_legs_quote_is_refused(
    lake: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`read_sealed` gives a fault for each leg it lacks, so this guards a read that breaks that."""
    whole = qs.read_sealed

    def without_uso(*args, **named):
        read = whole(*args, **named)
        return replace(read, quotes={GLD: read.quotes[GLD]})

    monkeypatch.setattr(qs, "read_sealed", without_uso)
    found = qs.measure(
        FolderBucket(lake),
        tmp_path / "m",
        CHAN,
        NARROW,
        NARROW,
        clock=Clock(),
        master=MASTER,
        kinds=KINDS,
    )
    assert (found.quotes, found.refused) == ({}, {NARROW: {"no quote"}})


def test_a_round_trip_charges_the_buy_and_the_sale() -> None:
    schedule = LinearCostModel(CHAN).stated()
    # 5,000 dollars at 50 is 100 shares: 0.0031 and 0.70 bought, and 0.1256 and 0.70 sold.
    assert qs.round_trip(schedule, USO, d("5000"), d("50")) == d("1.5287") / 5000


@pytest.mark.parametrize(
    ("value", "rounded"),
    [
        ("0.0000244", "0.000025"),
        ("0.00002401", "0.000025"),
        ("0.000024", "0.000024"),
        ("0.0000996", "0.00010"),
        ("0", "0"),
    ],
)
def test_a_term_is_rounded_up_to_two_digits(value: str, rounded: str) -> None:
    assert qs.round_up(d(value)) == d(rounded)


def test_half_the_spread_is_a_share_of_the_midpoint() -> None:
    assert qs.half_spread(quote("GLD", "99", "101", at(NARROW))) == d("0.01")


def test_a_session_the_copy_does_not_hold_stops_the_run(lake: Path) -> None:
    past = UNSHARED + timedelta(days=7)
    code, out, err = run(lake, last=past)
    assert (code, out) == (1, "")
    assert err.startswith("quoted_spread: the manifest lists no sealed quotes of GLD, USO for ")
    assert str(lake) not in err


def test_too_few_sessions_for_a_mean_stop_the_run(lake: Path) -> None:
    code, out, err = run(lake, last=NARROW)
    assert (code, out) == (1, "")
    assert "1 sessions hold quotes a decision accepts, and a mean needs 2" in err
    code, out, err = run(lake, last=WIDE)
    assert (code, err) == (0, "") and "2 of 2 sessions are counted" in out


def test_a_strategy_with_an_order_outside_the_closing_auction_is_refused(tmp_path: Path) -> None:
    # `drill_rest` closes at the auction and opens with a market order that fills at once.
    code, out, err = run(tmp_path, "--strategy", "drill_rest")
    assert (code, out) == (1, "")
    assert 'drill_rest does not hold order = "market_on_close" alone under [execution]' in err


def test_a_strategy_that_closes_outside_the_auction_is_refused(tmp_path: Path) -> None:
    data = (STRATEGIES / "chan_bollinger.toml").read_bytes()
    alone = b'order = "market_on_close"\n'
    assert data.count(alone) == 1
    more = alone + b'close_order = "market"\nclose_minutes = 20\n'
    mixed = parse_strategy("mixed", data.replace(alone, more))
    with pytest.raises(Halt, match="mixed does not hold"):
        qs.measure(
            FolderBucket(tmp_path), tmp_path / "m", mixed, NARROW, OLD, clock=Clock(), master=MASTER
        )


@pytest.mark.parametrize(("kind", "named"), [(OSError, "OSError: "), (Halt, "")])
def test_an_error_that_names_folders_prints_none(
    lake: Path, monkeypatch: pytest.MonkeyPatch, kind: type[Exception], named: str
) -> None:
    def broken(*args: object, **kwargs: object) -> None:
        raise kind(f"{lake}/manifest.jsonl and /elsewhere/x went missing")

    monkeypatch.setattr(qs, "measure", broken)
    said = f"quoted_spread: {named}<lake>/manifest.jsonl and <path> went missing\n"
    assert run(lake) == (1, "", said)


def test_a_strategy_that_writes_no_quote_limits_is_refused(tmp_path: Path) -> None:
    data = (STRATEGIES / "chan_bollinger.toml").read_bytes()
    cut = data.replace(b"[data.quotes]", b"").replace(b"max_age_seconds = 180", b"")
    bare = parse_strategy("bare", cut.replace(b"max_spread_share = 0.002", b""))
    with pytest.raises(Halt, match="writes no quote limits"):
        qs.measure(
            FolderBucket(tmp_path), tmp_path / "m", bare, NARROW, OLD, clock=Clock(), master=MASTER
        )
