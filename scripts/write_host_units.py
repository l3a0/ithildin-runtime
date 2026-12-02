"""Write every environment's host files under host/, from runtime/units.py.

Run it after a change to the release's table or to runtime/units.py:

    uv run python scripts/write_host_units.py

tests/test_host_units.py fails while a committed file differs from what it writes.
"""

from ithildinruntime.runtime.units import main

if __name__ == "__main__":
    main(["host"])
