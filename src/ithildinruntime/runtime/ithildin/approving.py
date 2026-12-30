"""The repository whose `main` approves a strategy bundle, as the owner's laptop names it.

The owner's merge is what approves a registration. The image's are approved on this repository's
`main`. A bundle's files are kept in another repository, which no tracked file here names, so the
owner's own configuration does, in `SETTING`:

    repository = "<owner>/<name>"
    folder = "<the folder there that a bundle is built from>"

`ithildin sample open` and `ithildin sample withdraw` read that repository's `main` through `gh`,
under the owner's own login, and build the bundle its folder makes. No line this module writes
holds the repository's name, since a person may paste one into a public issue.

Whoever can write that file chooses what counts as approved, so it is the owner's to write.
"""

from __future__ import annotations

import re
import tempfile
import tomllib
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from ithildinruntime.core import Bundle, Halt, build_bundle, read_bundle, sha256_of

from .release_check import GhCli, GitHub, Refused, Unreachable

__all__ = ["SETTING", "Approving", "approved_bundle", "approving"]

SETTING = Path.home() / ".config" / "ithildin-runtime" / "approving.toml"
# The setting as a line names it, with no path of the machine's own.
_SAID = "~/.config/ithildin-runtime/approving.toml"
_REPOSITORY = re.compile(r"[A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100}")
_FORM = (
    'It holds two lines, repository = "<owner>/<name>" and folder = "<the folder there that a '
    'bundle is built from>"'
)


@dataclass(frozen=True)
class Approving:
    """The approving repository, the folder of it a bundle is built from, and how it is read."""

    repository: str
    folder: str
    github: GitHub


def approving(setting: Path = SETTING) -> Approving:
    """What the owner's configuration names, or a refusal that names the setting."""
    try:
        held = tomllib.loads(setting.read_bytes().decode("utf-8"))
    except FileNotFoundError:
        raise Refused(
            f"no repository is configured whose main approves a bundle. The owner names it in "
            f"{_SAID}. {_FORM}"
        ) from None
    except (OSError, ValueError, RecursionError) as error:
        raise Refused(f"{_SAID} could not be read ({type(error).__name__}). {_FORM}") from None
    repository, folder = held.get("repository"), held.get("folder")
    if (
        set(held) != {"repository", "folder"}
        or not isinstance(repository, str)
        or _REPOSITORY.fullmatch(repository) is None
        or not isinstance(folder, str)
        or not folder
        or PurePosixPath(folder).is_absolute()
        or ".." in PurePosixPath(folder).parts
    ):
        raise Refused(f"{_SAID} does not have its form. {_FORM}")
    return Approving(repository, folder, GhCli(repository))


def approved_bundle(where: Approving, into: Path) -> Bundle:
    """The bundle the approving repository's `main` makes, its files unpacked under `into`."""
    try:
        root = where.github.tree("main", Path(tempfile.mkdtemp(dir=into)))
    except Unreachable as error:
        raise Unreachable(f"the approving repository could not be read: {error}") from None
    try:
        data = build_bundle(root / where.folder)
        return read_bundle(data, sha256_of(data))
    except OSError as error:
        raise Refused(
            f"the folder {_SAID} names could not be read on the approving repository's main "
            f"({type(error).__name__})"
        ) from None
    except Halt as halt:
        raise Refused(
            f"the approving repository's main makes no bundle this checkout takes: {halt.reason}"
        ) from None
