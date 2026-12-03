"""The step a page names for a person at the broker, which shadow replaces with its own.

Shadow's broker is the simulated one, which has no site to check or cancel at,
so every page that would send a person there names `NO_SITE` on shadow and the
broker's step everywhere else. #207 item 4 gives the rule.
"""

from __future__ import annotations

import pytest

from ithildinruntime.core import Mode
from ithildinruntime.core.broker_step import NO_SITE, site_step
from ithildinruntime.runtime import entry

STEP = "cancel what rests at the broker's own console"


@pytest.mark.parametrize("mode", [Mode.BACKTEST, Mode.PAPER, Mode.LIVE, None, "paper"])
def test_a_mode_with_a_broker_site_keeps_the_step(mode) -> None:
    assert site_step(mode, STEP) == STEP
    assert site_step(mode, STEP.capitalize()) == STEP.capitalize()


@pytest.mark.parametrize("mode", [Mode.SHADOW, "shadow"])
def test_shadow_names_no_site_in_the_steps_own_case(mode) -> None:
    assert site_step(mode, STEP) == NO_SITE
    assert site_step(mode, STEP.capitalize()) == NO_SITE[0].upper() + NO_SITE[1:]
    assert "console" not in NO_SITE and "simulated" in NO_SITE


def test_a_page_with_no_mode_names_both_steps_and_a_mode_names_its_own() -> None:
    assert entry.owner_step(Mode.PAPER) == entry.OWNER_STEP
    assert entry.owner_step(Mode.SHADOW) == NO_SITE
    both = entry.owner_step(None)
    assert both.startswith(entry.OWNER_STEP) and both.endswith(NO_SITE)
