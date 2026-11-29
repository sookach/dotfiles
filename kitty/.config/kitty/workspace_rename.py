"""ctrl+s, w, r: rename the workspace this window belongs to (label only). See DESIGN.md.

Two halves (DESIGN.md, "Control path"): main() asks for the name in an overlay window, then
kitty calls handle_result in its own process with the answer.
"""

from __future__ import annotations

import os
import sys

# Kitty runs kitten sources with exec(), so __file__ is undefined. Use the config dir.
_HERE = os.environ.get("KITTY_CONFIG_DIRECTORY") or os.path.expanduser("~/.config/kitty")
if _HERE not in sys.path:  # kittens may not have their own dir on sys.path
    sys.path.insert(0, _HERE)

from workspaces import actions  # noqa: E402
from workspaces.kitten_util import quiet, run_in_kitty  # noqa: E402


def main(args: list[str]) -> str:
    """Runs in an overlay window. Only asks for the name: an overlay has no way to talk to
    kitty (remote control is off), so the answer is returned and handle_result applies it."""
    try:
        return input("New workspace name: ").strip()
    except EOFError:
        return ""


main = quiet(main)


def handle_result(args: list[str], answer: str, target_window_id: int, boss) -> None:
    if answer:  # blank or cancelled: leave the name alone
        run_in_kitty(boss, target_window_id, "Rename workspace", lambda win: actions.rename_window_workspace(win, answer),
                     remote=("rename_workspace", answer))
