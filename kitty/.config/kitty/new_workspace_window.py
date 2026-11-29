"""cmd+n: new OS window running the workspace picker. See DESIGN.md.

The picker runs as the new OS window's only window; choosing a workspace (or the
"new workspace" entry) opens it there, so cmd+n never leaves an empty window behind.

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

from workspaces import kitty_remote  # noqa: E402
from workspaces.kitten_util import run_in_kitty  # noqa: E402


def main(args: list[str]) -> str:
    """Unused. handle_result is marked no_ui, so kitty calls it directly and never starts a kitten process."""
    return ""


@result_handler(no_ui=True)
def handle_result(args: list[str], answer: str, target_window_id: int, boss) -> None:
    run_in_kitty(
        boss, target_window_id, "New workspace", lambda win: kitty_remote.launch_picker_os_window(), needs_window=False
    )
