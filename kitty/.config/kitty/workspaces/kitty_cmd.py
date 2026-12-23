"""Pure helpers for talking to kitty: argv builders and readers of `kitten @ ls` JSON.

Nothing here runs a process except resolving binary paths. That is what makes it
testable without kitty. The side-effecting code lives in kitty_remote.py. The zmx
command line is built in hosts.py, because it depends on where the workspace lives.
"""

from __future__ import annotations

import os
import re
import shutil
from typing import Any

KITTY_FALLBACK = "/Applications/kitty.app/Contents/MacOS/kitty"
KITTEN_FALLBACK = "/Applications/kitty.app/Contents/MacOS/kitten"
VAR_WORKSPACE = "kitty_workspace"
VAR_WINDOW = "kitty_window"
VAR_HOST = "kitty_host"  # the ssh address of the workspace's machine; not set for this machine
PLACEMENTS = ("tab", "vsplit", "hsplit")


# ---- binaries -----------------------------------------------------------------


def kitty_bin() -> str:
    """kitty itself. `kitty +launch <file>` runs one of our Python files with kitty's own Python."""
    return shutil.which("kitty") or KITTY_FALLBACK


def kitten_bin() -> str:
    # Kitten children may not inherit the interactive PATH; prefer absolute paths.
    return shutil.which("kitten") or KITTEN_FALLBACK


# ---- argv builders ------------------------------------------------------------


def launch_argv(
    *,
    kind: str,  # "os-window" | "tab" | "window"
    cmd: list[str],
    cwd: str | None = None,
    match: str | None = None,  # the tab to launch into, e.g. tab_match(12)
    location: str | None = None,
    tab_title: str | None = None,
    user_vars: dict[str, str] | None = None,  # set on the new window as it is created
) -> list[str]:
    argv = ["launch", f"--type={kind}"]
    for name, value in (user_vars or {}).items():
        argv += ["--var", f"{name}={value}"]
    if match:
        argv += ["--match", match]
    if location:
        argv += ["--location", location]
    if tab_title:
        argv += ["--tab-title", tab_title]
    if cwd and os.path.isdir(os.path.expanduser(cwd)):
        argv += ["--cwd", os.path.expanduser(cwd)]
    return argv + cmd


def workspace_vars(ws_id: str, win_id: str, host_address: str | None = None) -> dict[str, str]:
    """The user variables that link a kitty window to its stored window (DESIGN.md, Linkage)."""
    linked = {VAR_WORKSPACE: ws_id, VAR_WINDOW: win_id}
    if host_address:
        linked[VAR_HOST] = host_address
    return linked


def focus_argv(ws_id: str, host_address: str | None = None) -> list[str]:
    match = f"var:^{VAR_WORKSPACE}$=^{re.escape(ws_id)}$"
    if host_address:
        match = f"{match} and var:^{VAR_HOST}$=^{re.escape(host_address)}$"
    else:
        match = f"{match} and not var:^{VAR_HOST}$=.+"
    return ["focus-window", "--match", match]


def focus_window_argv(kitty_win_id: int) -> list[str]:
    return ["focus-window", "--match", f"id:{kitty_win_id}"]


def tab_match(kitty_win_id: int) -> str:
    """Match expression for the tab that holds a kitty window.

    For the commands that match tabs (`launch`, `set-tab-title`). Not `id:N`: for those
    commands kitty looks for a tab with id N first and only falls back to window N when
    no tab has that id. Tab ids and window ids are separate counters, so `id:<window id>`
    can name some other tab.
    """
    return f"window_id:{kitty_win_id}"


def close_argv(kitty_win_id: int) -> list[str]:
    return ["close-window", "--match", f"id:{kitty_win_id}"]


def placement_from_args(args: list[str]) -> str:
    """Kitty passes the kitten's own path as args[0], so search for a known placement word."""
    return next((a for a in args if a in PLACEMENTS), "tab")


# ---- readers of `kitten @ ls` output -------------------------------------------


def windows(state: list[dict[str, Any]]):
    """Every kitty window in every OS window and tab."""
    for osw in state:
        for tab in osw.get("tabs", []):
            yield from tab.get("windows", [])


def window_var(state: list[dict[str, Any]], kitty_win_id: int | None, key: str) -> str | None:
    """A user variable of one kitty window, or None if the window or variable is missing."""
    for w in windows(state):
        if w.get("id") == kitty_win_id:
            return (w.get("user_vars") or {}).get(key)
    return None


def current_workspace_id(state: list[dict[str, Any]], kitty_win_id: int | None) -> str | None:
    """The workspace a kitty window belongs to, or None."""
    return window_var(state, kitty_win_id, VAR_WORKSPACE)


def window_cwd(state: list[dict[str, Any]], kitty_win_id: int) -> str | None:
    for w in windows(state):
        if w.get("id") == kitty_win_id:
            return w.get("cwd") or None
    return None


def windows_of_workspace(
    state: list[dict[str, Any]], ws_id: str, host_address: str | None = None
) -> list[dict[str, Any]]:
    """Kitty windows belonging to `ws_id` on `host_address` (None: this machine)."""
    target_host = host_address or None
    return [
        w
        for w in windows(state)
        if (w.get("user_vars") or {}).get(VAR_WORKSPACE) == ws_id
        and ((w.get("user_vars") or {}).get(VAR_HOST) or None) == target_host
    ]


def open_window_map(state: list[dict[str, Any]], ws_id: str, host_address: str | None = None) -> dict[str, int]:
    """stored win_id -> kitty window id, for the windows open in kitty of the workspace `ws_id`
    on the machine at `host_address` (None: this machine).

    The machine is part of the question: a workspace on another machine can carry the same id.
    """
    out: dict[str, int] = {}
    for w in windows_of_workspace(state, ws_id, host_address):
        linked = w.get("user_vars") or {}
        win_id = linked.get(VAR_WINDOW)
        if win_id:
            out[win_id] = w["id"]
    return out


def tab_windows(state: list[dict[str, Any]], kitty_win_id: int | None) -> list[dict[str, Any]]:
    """The windows of the tab containing `kitty_win_id` (empty if not found)."""
    for osw in state:
        for tab in osw.get("tabs", []):
            wins = tab.get("windows", [])
            if any(w.get("id") == kitty_win_id for w in wins):
                return wins
    return []


def os_window_windows(state: list[dict[str, Any]], kitty_win_id: int) -> list[dict[str, Any]]:
    """Every kitty window in the same OS window as `kitty_win_id`."""
    for osw in state:
        wins = [w for tab in osw.get("tabs", []) for w in tab.get("windows", [])]
        if any(w.get("id") == kitty_win_id for w in wins):
            return wins
    return []
