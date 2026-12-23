"""Lifecycle actions behind the kittens and the watcher. See DESIGN.md.

Each function reads the current kitty state, changes the store, then performs
kitty actions. Save happens before the kitty action that a crash could interrupt.

The store and zmx are those of the machine the window's workspace lives on (host_of).
"""

from __future__ import annotations

import contextlib
import subprocess
from typing import Any

from . import kitty_cmd as kc
from . import kitty_remote as kr
from . import ops, storage
from .hosts import LOCAL, Host, Ssh
from .models import STATE_DETACHED, Workspace


ZMX_KILL_TIMEOUT = 5.0  # seconds


def _launch_zmx_window(
    kind: str,
    ws_id: str,
    win_id: str,
    cwd: str | None,
    match: str | None,
    tab_label: str | None,
    location: str | None = None,
    host: Host = LOCAL,
) -> int:
    """Launch a kitty window attached to zmx session `win_id` on `host`, tagged as part of workspace `ws_id`."""
    command, launch_cwd = host.attach_command(win_id, cwd)
    return kr.launch(
        kind,
        command,
        cwd=launch_cwd,
        match=match,
        tab_title=tab_label,
        location=location,
        user_vars=kc.workspace_vars(ws_id, win_id, host.address),
    )


def _kill_zmx(win_ids: str | list[str], host: Host = LOCAL) -> None:
    """End one or more zmx sessions in a single call. A failure is ignored: a non-zero exit,
    a zmx that cannot be found or started, or one that does not finish in time. The callers go
    on to close the kitty window(s).

    window_kill.py calls this on kitty's UI thread, so kitty is frozen while `zmx kill` runs.
    The timeout caps that at ZMX_KILL_TIMEOUT seconds; it does not make the call asynchronous.
    (For a workspace on another machine the whole action runs in a background process.)
    """
    ids = [win_ids] if isinstance(win_ids, str) else list(win_ids)
    if not ids:
        return
    try:
        subprocess.run(host.zmx_argv("kill", *ids), capture_output=True, text=True, timeout=ZMX_KILL_TIMEOUT)
    except (subprocess.TimeoutExpired, OSError):
        pass


def _next_default_label(host: Host = LOCAL) -> str:
    """Default `workspace N` label starting at count + 1, advancing past any existing name."""
    existing = storage.list_all(host)
    used = {w.label for w in existing}
    n = len(existing) + 1
    while f"workspace {n}" in used:
        n += 1
    return f"workspace {n}"


def create_workspace(label: str | None = None, host: Host = LOCAL) -> Workspace:
    """A new workspace with one shell window, stored on `host`. The caller opens it (the picker's New workspace)."""
    ws = ops.new_workspace(label=label or _next_default_label(host))
    win = ops.add_window(ws, label="shell", cwd=None)
    ops.set_state(ws, win.id, STATE_DETACHED)  # not open until open_workspace succeeds
    storage.save(ws, host)
    return ws


def host_of(state: list[dict[str, Any]], kitty_win_id: int | None) -> Host:
    """The machine the window's workspace lives on; this machine for a window in no workspace.

    Another machine is refused inside kitty's own process, where every window would freeze
    while it answers. The kittens hand such an action to a background process instead
    (kitten_util.run_in_kitty, workspace_action.py).
    """
    address = kc.window_var(state, kitty_win_id, kc.VAR_HOST)
    if not address:
        return LOCAL
    if kr.in_kitty():
        raise RuntimeError(f"For a workspace on {address} this has to run in the background.")
    return Ssh(address)


def new_window(
    kitty_win_id: int | None, where: str = "tab", cwd: str | None = None
) -> str:
    """cmd+t (where='tab'), ctrl+s v (where='vsplit'), ctrl+s n (where='hsplit').

    Adds a zmx-backed window to the current workspace. Starts a new workspace if
    the current window has none. A split goes into the current window's tab.
    """
    if where not in kc.PLACEMENTS:
        raise ValueError(f"unknown placement {where!r}")
    state: list[dict[str, Any]] = kr.ls()
    host = host_of(state, kitty_win_id)
    ws_id = kc.current_workspace_id(state, kitty_win_id)
    cur_win = kc.window_var(state, kitty_win_id, kc.VAR_WINDOW)
    with host.exclusive():
        ws = storage.load(ws_id, host) if ws_id else None
        if cwd is None and kitty_win_id is not None:
            if host.address is None:
                cwd = kc.window_cwd(state, kitty_win_id)
            else:
                # kitty knows the directory ssh was started in, on this machine. The new
                # window starts where its source window was started, on the other machine.
                source = ops.find_window(ws, cur_win) if ws is not None and cur_win else None
                cwd = source[1].cwd if source else None
        created = ws is None
        if ws is None:
            ws = ops.new_workspace(label=_next_default_label(host))
            where = "tab"  # nothing to split from yet

        tab_id = None
        if where != "tab" and cur_win:
            tab = ops.tab_for_window(ws, cur_win)
            tab_id = tab.id if tab else None
        if where != "tab" and tab_id is None:
            where = "tab"

        win = ops.add_window(
            ws,
            label="shell",
            cwd=cwd,
            tab_id=tab_id,
            placement=where if where != "tab" else None,
        )
        storage.save(ws, host)
        if host.address is None:
            storage.add_open_id(ws.id)  # for startup restore, which cannot log in to another machine
    # kitty is called only now, without the lock (Host.exclusive).
    try:
        if where == "tab":
            match = kc.tab_match(kitty_win_id) if kitty_win_id is not None else None
            _launch_zmx_window("tab", ws.id, win.id, cwd, match, "shell", host=host)
        else:
            _launch_zmx_window(
                "window", ws.id, win.id, cwd, kc.tab_match(kitty_win_id), None, location=where, host=host
            )
    except Exception:
        with contextlib.suppress(Exception):  # the launch's own error is the one to report
            _forget_window(ws.id, win.id, host, created)
        raise
    return ws.id


def _forget_window(ws_id: str, win_id: str, host: Host, with_workspace: bool) -> None:
    """Undo the record of a window that did not open; also of its workspace, if that was made for it."""
    with host.exclusive():
        ws = storage.load(ws_id, host)
        if ws is None:
            return
        ops.remove_window(ws, win_id)
        if with_workspace and not ws.tabs:
            storage.delete(ws_id, host)
            if host.address is None:
                storage.remove_open_id(ws_id)
        else:
            storage.save(ws, host)


def kill_window(kitty_win_id: int) -> bool:
    """ctrl+s, shift+x: remove one window from its workspace, kill its zmx session, close it."""
    state = kr.ls()
    host = host_of(state, kitty_win_id)
    ws_id = kc.current_workspace_id(state, kitty_win_id)
    win_id = kc.window_var(state, kitty_win_id, kc.VAR_WINDOW)
    with host.exclusive():
        ws = storage.load(ws_id, host) if ws_id else None
        if ws is not None and win_id:
            ops.remove_window(ws, win_id)
            storage.save(ws, host)
    if win_id:
        _kill_zmx(win_id, host)
    kr.run_close(kitty_win_id)
    return win_id is not None


def kill_workspace(ws_id: str, anchor: int | None, host: Host = LOCAL) -> int:
    """Kill a workspace stored on `host`: its zmx sessions die, its windows close, and it is deleted.

    Returns the number of windows it had. The store entry goes first, so the watcher
    sees nothing to detach when the kitty windows close. The anchor closes last, since
    the picker overlay may be running over it.
    """
    # Asked before the lock is taken (Host.exclusive), and before anything is deleted: if kitty
    # does not answer, nothing has happened yet.
    open_map = kc.open_window_map(kr.ls(), ws_id, host.address)
    with host.exclusive():
        ws = storage.load(ws_id, host)
        if ws is None:
            raise KeyError(ws_id)
        storage.delete(ws_id, host)
    if host.address is None:
        storage.remove_open_id(ws_id)  # the list for startup restore: this machine's workspaces only
    win_ids = [win.id for tab in ws.tabs for win in tab.windows]
    _kill_zmx(win_ids, host)
    for kid in open_map.values():
        if kid != anchor:
            kr.run_close(kid)
    if anchor is not None and anchor in open_map.values():
        kr.run_close(anchor)
    return len(win_ids)


def close_workspace_window(anchor: int) -> int:
    """cmd+shift+w: close this workspace's windows in the current OS window (Rex's 'close
    workspace window'). They are detached, not killed, and the workspace stays in the
    store. Plain windows in that OS window are left alone. Returns how many closed.
    """
    state = kr.ls()
    ws_id = kc.current_workspace_id(state, anchor)
    if not ws_id:
        return 0
    # A workspace on another machine: its windows are only closed here. The watcher sees
    # each one close and has it marked detached there, in the background.
    anchor_host = kc.window_var(state, anchor, kc.VAR_HOST) or None
    on_this_machine = anchor_host is None
    ws: Workspace | None = None
    if on_this_machine:
        try:
            ws = storage.load(ws_id)
        except storage.StoreError:
            # A damaged store file must not block closing the workspace window;
            # leave the file untouched, remove it from _open.json, and close its windows.
            ws = None
    mine = [
        w
        for w in kc.os_window_windows(state, anchor)
        if (w.get("user_vars") or {}).get(kc.VAR_WORKSPACE) == ws_id
        and ((w.get("user_vars") or {}).get(kc.VAR_HOST) or None) == anchor_host
    ]
    if ws is not None:
        for w in mine:
            win_id = (w.get("user_vars") or {}).get(kc.VAR_WINDOW)
            if win_id:
                ops.set_state(ws, win_id, STATE_DETACHED)
        storage.save(ws)
    if on_this_machine and len(mine) == len(kc.windows_of_workspace(state, ws_id, None)):
        storage.remove_open_id(ws_id)
    # Anchor last: it may be the window the kitten runs in.
    for w in sorted(mine, key=lambda w: w.get("id") == anchor):
        kr.run_close(w["id"])
    return len(mine)


def rename_tab(anchor: int, label: str) -> str:
    """Rename the tab that `anchor` is in: the stored label (so it survives a restart) and kitty's title."""
    state = kr.ls()
    host = host_of(state, anchor)
    ws_id = kc.current_workspace_id(state, anchor)
    if not ws_id:
        raise ValueError("this window is not in a workspace")
    with host.exclusive():
        ws = storage.load(ws_id, host)
        if ws is None:
            raise KeyError(ws_id)
        win_id = kc.window_var(state, anchor, kc.VAR_WINDOW)
        tab = ops.tab_for_window(ws, win_id) if win_id else None
        if tab is None:
            raise KeyError(f"window {anchor} has no tab in its workspace")
        tab.label = label
        storage.save(ws, host)
    kr.run_set_tab_title(anchor, label)
    return label


def rename_workspace(ws_id: str, label: str, host: Host = LOCAL) -> None:
    with host.exclusive():
        ws = storage.load(ws_id, host)
        if ws is None:
            raise KeyError(ws_id)
        ops.rename(ws, label)
        storage.save(ws, host)


def rename_window_workspace(kitty_win_id: int, label: str) -> None:
    """ctrl+s, w, r: rename the workspace that a window belongs to."""
    state = kr.ls()
    ws_id = kc.current_workspace_id(state, kitty_win_id)
    if not ws_id:
        raise ValueError("This window is not in a workspace.")
    rename_workspace(ws_id, label, host_of(state, kitty_win_id))


def detached_windows(
    state: list[dict[str, Any]], host: Host = LOCAL, workspaces: list[Workspace] | None = None
) -> list[dict[str, Any]]:
    """Every window stored on `host` that is not open in kitty, across all its workspaces.

    `workspaces`: the host's workspaces, from a caller that has read them already (asking
    another machine again is slow).
    Each item: {"ws_id", "ws_label", "ws_open", "tab_label", "win_id", "win_label", "cwd"}.
    """
    out: list[dict[str, Any]] = []
    for ws in storage.list_all(host) if workspaces is None else workspaces:
        open_map = kc.open_window_map(state, ws.id, host.address)
        for tab in ws.tabs:
            for win in tab.windows:
                if win.id not in open_map:
                    out.append(
                        {
                            "ws_id": ws.id,
                            "ws_label": ws.label,
                            "ws_open": bool(open_map),
                            "tab_label": tab.label,
                            "win_id": win.id,
                            "win_label": win.label,
                            "cwd": win.cwd,
                        }
                    )
    return out


def prune_window(ws_id: str, win_id: str, host: Host = LOCAL) -> None:
    """Drop a detached window for good: end its zmx session and remove it from the store of `host`.

    Refuses an open window: close it first. The workspace itself is kept, even if this
    was its last window (an empty workspace is valid, as with Rex's empty sessions).
    """
    state = kr.ls()
    if win_id in kc.open_window_map(state, ws_id, host.address):
        raise RuntimeError("that window is open; close it first")
    with host.exclusive():
        ws = storage.load(ws_id, host)
        if ws is None:
            raise KeyError(ws_id)
        if not ops.remove_window(ws, win_id):
            raise KeyError(win_id)
        storage.save(ws, host)
    _kill_zmx(win_id, host)


def mark_closed(ws_id: str, win_id: str, host: Host = LOCAL, exited: bool = False) -> bool:
    """Called by the watcher when a kitty window closes: the window is detached, not killed.

    `exited`: its shell was left (`exit`, ctrl+d), so there is nothing to come back to. The
    window is then removed, as cmd+w removes one. The workspace is kept, also when it is empty.
    """
    with host.exclusive():
        ws = storage.load(ws_id, host)
        if ws is None or ops.find_window(ws, win_id) is None:
            return False  # already removed (killed) or unknown
        if exited:
            ops.remove_window(ws, win_id)
        else:
            ops.set_state(ws, win_id, STATE_DETACHED)
        storage.save(ws, host)
    return True
