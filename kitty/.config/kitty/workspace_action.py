"""Runs one workspace action as a background process of kitty. See DESIGN.md, "Control path".

For a window whose workspace is on another machine. kitty must never wait for another
machine: every window would freeze meanwhile. So a key pressed in such a window makes kitty
start this file in the background and carry on (kitten_util.run_in_kitty), and so does a
window closing (workspace_watcher.py). The work is the same as for a workspace on this
machine, workspaces/actions.py, with the other machine reached over its shared ssh
connection. kitty starts the process with `--allow-remote-control`, so it can open and close
windows. For a window that closed, the watcher starts it without that: recording the close
needs nothing from kitty.

One argument, a JSON list: [title, action, arguments...]. `title` heads kitty's error window
if the action fails. Without a title the failure is only printed.
"""

from __future__ import annotations

import json
import os
import sys

# Kitty runs this with `kitty +launch`, from any directory. Use the config dir.
_HERE = os.environ.get("KITTY_CONFIG_DIRECTORY") or os.path.expanduser("~/.config/kitty")
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from workspaces import actions, hosts, kitty_cmd, kitty_remote  # noqa: E402

def _for_remote_window(action):
    """`action` for the window a key was pressed in, a window of a workspace on another machine.

    This runs a moment after the key. If the window has closed since, or is not such a
    window, nothing is done: the action would otherwise treat it as a window of this machine.
    """

    def run(kitty_win_id, *args):
        gone = type(kitty_win_id) is not int or not kitty_cmd.window_var(kitty_remote.ls(), kitty_win_id, kitty_cmd.VAR_HOST)
        if gone:
            raise RuntimeError("The window this was for has closed.")
        action(kitty_win_id, *args)

    return run


# What each action name runs. The arguments are the function's own; where there is a kitty
# window id, it comes first.
ACTIONS = {
    "new_window": _for_remote_window(actions.new_window),  # window id, "tab" | "vsplit" | "hsplit"
    "kill_window": _for_remote_window(actions.kill_window),  # window id
    "rename_tab": _for_remote_window(actions.rename_tab),  # window id, name
    "rename_workspace": _for_remote_window(actions.rename_window_workspace),  # window id, name
    "mark_closed": lambda ws_id, win_id, address, exited: actions.mark_closed(ws_id, win_id, hosts.Ssh(address), exited),
}


def _request(args: list[str]) -> tuple[str, str, list]:
    """(title, action, arguments) from the one argument. ValueError if it is not such a request."""
    try:
        request = json.loads(args[0])
    except (IndexError, ValueError) as e:
        raise ValueError(f"not a request: {e}") from e
    if not isinstance(request, list) or len(request) < 2 or not all(isinstance(x, str) for x in request[:2]):
        raise ValueError("not a request: expected [title, action, arguments...]")
    if request[1] not in ACTIONS:
        raise ValueError(f"not a request: unknown action {request[1]!r}")
    return request[0], request[1], request[2:]


def main(args: list[str]) -> int:
    title, name = "", "request"
    try:
        title, name, arguments = _request(args)
        ACTIONS[name](*arguments)
        return 0
    except Exception as e:
        print(f"workspaces: {title or name}: {e}", file=sys.stderr)
        if title:
            try:
                kitty_remote.show_error(title, str(e))
            except RuntimeError:
                pass  # kitty cannot be reached; the printed line is all there is
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
