# /// script
# requires-python = ">=3.12"
# dependencies = ["pillow==13.0.0"]
# ///
"""Draw the tab icons `ithildin dashboard` serves, one for each verdict the page shows.

Each icon is the build board's, `.github/board/favicon.ico`, with a dot in its lower
right corner in the colour the page gives that verdict in dark mode, so a person sees
the worst verdict from a background tab. `icon.ico` is the board's icon unchanged,
which the page shows until a reading arrives and where the tool's table names no
account in any environment.

Run it with `uv run scripts/dashboard_icons.py` after the board's icon or a verdict's
colour changes. Pillow is named in the block above, so neither the platform nor its
tests install it. tests/test_ithildin_dashboard.py reads each committed icon's dot
and checks it is the page's colour for that verdict.
"""

from __future__ import annotations

import io
from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
BOARD = ROOT / ".github" / "board" / "favicon.ico"
PAGE = ROOT / "src" / "ithildinruntime" / "runtime" / "ithildin" / "page"
# The dark-mode colours app.css gives each verdict: --good, --warn and --crit.
COLOURS = {"ok": "#0aac23", "warn": "#fbb315", "halt": "#ff6b6b"}
# The board icon's tile colour, which rings the dot so it stands off the glyph.
RING = (11, 16, 22, 255)
SIZES = (16, 32, 48)
# Each frame's dot is drawn this many times larger and scaled down, for a smooth edge.
_OVER = 8


def _dot(size: int, colour: str) -> Image.Image:
    big = size * _OVER
    layer = Image.new("RGBA", (big, big), (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    centre, radius, ring = big * 0.78, big * 0.18, big * 0.06
    outer = radius + ring
    draw.ellipse([centre - outer, centre - outer, centre + outer, centre + outer], fill=RING)
    draw.ellipse([centre - radius, centre - radius, centre + radius, centre + radius], fill=colour)
    return layer.resize((size, size), Image.Resampling.LANCZOS)


def _frames() -> dict[int, Image.Image]:
    board = Image.open(BOARD)
    assert isinstance(board, Image.Image) and hasattr(board, "ico")
    return {size: board.ico.getimage((size, size)).convert("RGBA") for size in SIZES}


def _ico(frames: dict[int, Image.Image]) -> bytes:
    out = io.BytesIO()
    largest = frames[max(SIZES)]
    largest.save(
        out,
        format="ICO",
        sizes=[(s, s) for s in SIZES],
        append_images=[frames[s] for s in SIZES if s != max(SIZES)],
    )
    return out.getvalue()


def main() -> None:
    frames = _frames()
    (PAGE / "icon.ico").write_bytes(BOARD.read_bytes())
    for verdict, colour in COLOURS.items():
        marked = {s: Image.alpha_composite(f, _dot(s, colour)) for s, f in frames.items()}
        (PAGE / f"icon-{verdict}.ico").write_bytes(_ico(marked))
        print(f"wrote icon-{verdict}.ico")


if __name__ == "__main__":
    main()
