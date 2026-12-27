"""The command that works out a strategy's gap terms from recorded quotes, for #912.

Every price is made up. Each made-up session holds one width, or one reason a
decision would refuse it, so a hand calculation gives every figure.
"""

from __future__ import annotations

import io
from collections.abc import Mapping
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from ithildinruntime.adapters import FolderBucket
from ithildinruntime.core import STRATEGIES, Halt, load_strategies, parse_strategy
from ithildinruntime.cost import LinearCostModel
from ithildinruntime.data.reference import QUOTE_SOURCE, QuoteKind, QuoteKindRow, QuoteKinds
from ithildinruntime.runtime import quoted_spread as qs
from tests.support import lake as lakes
from tests.support.quotes import quote
from tests.support.sealed import close_row, partition
from tests.support.segments import DAY, DAYS, GLD, TABLE, USO
from tests.test_data_source import Clock
from tests.test_quote_refusals import at, rows

FIRST = DAYS.index(DAY)
NARROW, WIDE, REFUSED, OLD = DAYS[FIRST : FIRST + 4]
(CHAN,) = load_strategies(STRATEGIES, ["chan_bollinger"])
KIND = QuoteKind("a bid and ask", "a sale", "consolidated", "shares", "Normal", "a close")
KINDS = QuoteKinds((QuoteKindRow(NARROW, QUOTE_SOURCE, NARROW, OLD, KIND, "a test"),))


def d(text: str) -> Decimal:
    return Decimal(text)


# GLD is 99.99 to 100.01 and then 99.97 to 100.03, so half its spread is 0.0001 and 0.0003
# of the midpoint. USO is 49.99 to 50.01 and then 49.96 to 50.04, so 0.0002 and 0.0008.
SIDES: Mapping[date, Mapping[str, tuple[float, float]]] = {
    NARROW: {"GLD": (99.99, 100.01), "USO": (49.99, 50.01)},
    WIDE: {"GLD": (99.97, 100.03), "USO": (49.96, 50.04)},
    # USO's 0.24 on 50 is 0.0048 of the midpoint, past the 0.002 the file writes.
    REFUSED: {"GLD": (99.99, 100.01), "USO": (49.88, 50.12)},
    OLD: {"GLD": (99.99, 100.01), "USO": (49.99, 50.01)},
}


@pytest.fixture
def lake(built_lake: Path, tmp_path: Path) -> Path:
    small = lakes.copy_lake(built_lake, tmp_path / "small", kept=())
    for day, sides in SIDES.items():
        for t, (bid, ask) in sides.items():
            # Four minutes is past the file's 180 seconds.
            backs = range(4, 31) if day == OLD else range(1, 31)
            made = rows(t, day, backs, bid=bid, ask=ask)
            partition(small, t, *made, close_row(t, TABLE.session(day).close), day=day)
    return small


def run(lake: Path, *args: str, last: date = OLD) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    given = ["--lake", str(lake), "--strategy", "chan_bollinger"]
    given += ["--from", str(NARROW), "--through", str(last), *args]
    code = qs.main(given, kinds=KINDS, clock=Clock(), out=out, err=err)
    return code, out.getvalue(), err.getvalue()


def test_each_sessions_half_spread_is_the_hand_calculations(lake: Path, tmp_path: Path) -> None:
    found = qs.measure(
        FolderBucket(lake), tmp_path / "m", CHAN, NARROW, OLD, clock=Clock(), kinds=KINDS
    )
    assert found.halves(GLD) == [d("0.0001"), d("0.0003")]
    assert found.halves(USO) == [d("0.0002"), d("0.0008")]
    assert found.refused[REFUSED] == {"too wide"}
    assert set(found.refused) == {REFUSED, OLD}


def test_what_it_prints(lake: Path) -> None:
    code, out, err = run(lake)
    assert (code, err) == (0, "")
    assert "2 of 4 sessions are counted" in out
    assert "too wide, 1" in out
    # The means are 0.0002 and 0.0005. With two sessions the standard error is half their gap.
    assert "| GLD | 0.0002000 | 0.0001000 | 0.00020 |" in out
    assert "| USO | 0.0005000 | 0.0003000 | 0.00050 |" in out
    # A round trip of one leg pays the SEC's 0.0000206, twice the gap, and per share FINRA's
    # 0.000195 and twice the audit trail's 0.000031, so 0.000257 over the price.
    # GLD: 0.0000206 + 0.00005 + 0.00000257 = 0.00007317, up to 0.000074.
    # USO: 0.0000206 + 0.00032 + 0.00000514 = 0.00034574, up to 0.00035.
    assert "| GLD | 0.000074 | 0.74 |" in out
    assert "| USO | 0.00035 | 3.48 |" in out
    for price in ("99.9", "100.0", "49.9", "50.0"):
        assert price not in out


def test_a_round_trip_charges_the_buy_and_the_sale() -> None:
    schedule = LinearCostModel(CHAN).stated()
    # 5,000 dollars at 50 is 100 shares: 0.0031 and 0.80 bought, and 0.1256 and 0.80 sold.
    assert qs.round_trip(schedule, USO, d("5000"), d("50")) == d("1.7287") / 5000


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
    past = OLD + timedelta(days=7)
    code, out, err = run(lake, last=past)
    assert (code, out) == (1, "")
    assert err.startswith("quoted_spread: the manifest lists no sealed quotes of GLD, USO for ")
    assert str(lake) not in err


def test_too_few_sessions_for_a_mean_stop_the_run(lake: Path) -> None:
    code, out, err = run(lake, last=NARROW)
    assert (code, out) == (1, "")
    assert "1 sessions hold quotes a decision would read, and a mean needs 2" in err


def test_a_strategy_that_writes_no_quote_limits_is_refused(tmp_path: Path) -> None:
    data = (STRATEGIES / "chan_bollinger.toml").read_bytes()
    cut = data.replace(b"[data.quotes]", b"").replace(b"max_age_seconds = 180", b"")
    bare = parse_strategy("bare", cut.replace(b"max_spread_share = 0.002", b""))
    with pytest.raises(Halt, match="writes no quote limits"):
        qs.measure(FolderBucket(tmp_path), tmp_path / "m", bare, NARROW, OLD, clock=Clock())
