"""cmd+shift+w: close this workspace's windows in this OS window (detached, not killed). See DESIGN.md.

Runs inside kitty with no overlay window (DESIGN.md, "Control path").
"""

from __future__ import annotations

import os
import sys

# Kitty runs kitten sources with exec(), so __file__ is undefined. Use the config dir.
_HERE = os.environ.get("KITTY_CONFIG_DIRECTORY") or os.path.expanduser("~/.config/kitty")
if _HERE not in sys.path:  # kittens may not have their own dir on sys.path
    sys.path.insert(0, _HERE)

from kittens.tui.handler import result_handler  # noqa: E402

from workspaces import actions  # noqa: E402
from workspaces.kitten_util import run_in_kitty  # noqa: E402


def main(args: list[str]) -> str:
    """Unused. handle_result is marked no_ui, so kitty calls it directly and never starts a kitten process."""
    return ""


def _close(kitty_win_id: int) -> None:
    if actions.close_workspace_window(kitty_win_id) == 0:
        raise ValueError("This window is not in a workspace.")


@result_handler(no_ui=True)
def handle_result(args: list[str], answer: str, target_window_id: int, boss) -> None:
    run_in_kitty(boss, target_window_id, "Close workspace window", _close)
