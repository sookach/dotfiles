"""Helpers shared by the kitten entry points. See DESIGN.md, "Control path"."""

from __future__ import annotations

import functools
import sys
from typing import Any, Callable

from . import kitty_cmd, kitty_remote


def quiet(main: Callable[[list[str]], str]) -> Callable[[list[str]], str]:
    """Wrap a kitten's main so ctrl+c exits cleanly instead of printing a traceback."""

    @functools.wraps(main)
    def wrapper(args: list[str]) -> str:
        try:
            return main(args)
        except KeyboardInterrupt:
            return ""

    return wrapper


def run_in_kitty(
    boss: Any,
    target_window_id: int,
    title: str,
    action: Callable[[Any], None],
    needs_window: bool = True,
    remote: tuple | None = None,
) -> None:
    """Run `action(window id)` from a kitten's handle_result, inside kitty's own process.

    kitty calls handle_result in its own process with its Boss object and the id of the
    window the kitten was run on (0 when there is none). Inside `action`, the workspaces
    package talks to kitty directly (kitty_remote.inside_kitty). A failure must not escape
    into kitty: it is shown in kitty's error window under `title`, and printed to kitty's
    stderr, because kitty shows no error window when it has no window open.

    With no window, does nothing, unless needs_window is False: then `action` gets None.

    `remote` is the same action for a window whose workspace is on another machine: its name
    in workspace_action.ACTIONS and its arguments after the window id. kitty must not wait
    for another machine, since every window would freeze. So for such a window kitty starts
    a background process that runs the action, and this returns at once.
    """
    win = target_window_id or None
    if win is None and needs_window:
        return
    message = None
    try:
        with kitty_remote.inside_kitty(boss, win):
            user_vars = getattr(boss.window_id_map.get(win), "user_vars", None) or {}
            if remote and user_vars.get(kitty_cmd.VAR_HOST):
                kitty_remote.run_in_background(title, remote[0], win, *remote[1:])
            else:
                action(win)
    except Exception as e:
        message = str(e)
    # Reported here, not in the except block: kitty's error window offers a Python traceback
    # whenever an exception is being handled, and these are plain messages for the user.
    if message is not None:
        print(f"workspaces: {title}: {message}", file=sys.stderr)
        boss.show_error(title, message)
