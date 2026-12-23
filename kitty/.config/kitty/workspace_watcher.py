"""Kitty watcher: when the kitty window of a workspace window closes, mark that window detached,
or remove it if its shell was left. See DESIGN.md.

Loaded with `watcher workspace_watcher.py` in kitty.conf. Runs inside kitty's
process, so it imports only the pure `workspaces` package. Errors are printed
to kitty's stderr and otherwise ignored, so they never break a window.
"""

from __future__ import annotations

import os
import sys
from typing import Any

# Kitty loads watchers with exec(), so __file__ is undefined. Use the config dir.
_HERE = os.environ.get("KITTY_CONFIG_DIRECTORY") or os.path.expanduser(
    "~/.config/kitty"
)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from workspaces import actions, hosts, kitty_cmd, kitty_remote  # noqa: E402


def on_close(boss: Any, window: Any, data: dict[str, Any]) -> None:
    try:
        user_vars = getattr(window, "user_vars", None) or {}
        ws_id = user_vars.get(kitty_cmd.VAR_WORKSPACE)
        win_id = user_vars.get(kitty_cmd.VAR_WINDOW)
        address = user_vars.get(kitty_cmd.VAR_HOST)
        if not (ws_id and win_id):
            return
        exited = user_vars.get(hosts.VAR_EXITED) == win_id
        if address:
            # The workspace is on another machine, and kitty must not wait for it: a
            # background process records the close there. If that fails (not connected),
            # the window stays marked open in that machine's store.
            with kitty_remote.inside_kitty(boss, None):
                kitty_remote.run_in_background("", "mark_closed", ws_id, win_id, address, exited, control=False)
        else:
            actions.mark_closed(ws_id, win_id, exited=exited)
    except Exception as e:
        print(f"workspace_watcher on_close: {e}", file=sys.stderr)

