"""Side-effecting kitty operations: everything here runs kitty remote-control commands. See DESIGN.md.

Pure argv builders and state readers live in kitty_cmd.py. The functions here combine
them with kitty commands and with the store to open, reattach, and place workspaces.

Every command goes through _run(), which has two transports (DESIGN.md, "Control path"):
- a `kitten @` subprocess, for code running in a kitty window (the picker, startup restore,
  the self-test) or as a background process of kitty (workspace_action.py). kitty must have
  started it with `--allow-remote-control`.
- kitty's own process, inside an inside_kitty() block, for the key-bound kittens.
"""

from __future__ import annotations

import contextlib
import json
import os
import shlex
import subprocess
from typing import Any, Iterator

from . import kitty_cmd as kc
from . import ops, storage
from .hosts import LOCAL, Host
from .models import STATE_DETACHED, STATE_OPEN, Window, Workspace
from .ops import set_state


# Set by inside_kitty() to (boss, window). While set, _run() calls kitty directly.
_inside: tuple[Any, Any] | None = None


@contextlib.contextmanager
def inside_kitty(boss: Any, kitty_win_id: int | None) -> Iterator[None]:
    """Send this module's kitty commands through kitty's own process for the block.

    For code that kitty itself runs: a kitten's handle_result. `boss` is kitty's Boss object
    and `kitty_win_id` is the window the kitten was run on. Commands then go through
    boss.call_remote_control(), which kitty documents for kittens. It takes the arguments
    of `kitten @`, needs no subprocess, and works with allow_remote_control off.

    It is not identical to `kitten @`: a command with no output returns None (here ""),
    and argument handling done by the `kitten` client is skipped (set-tab-title does not
    expand backslash escapes). The calls run on kitty's UI thread, so keep the block short.
    """
    global _inside
    previous = _inside
    _inside = (boss, boss.window_id_map.get(kitty_win_id))
    try:
        yield
    finally:
        _inside = previous


def in_kitty() -> bool:
    """Whether this code is running in kitty's own process (inside an inside_kitty() block)."""
    return _inside is not None


def _control_fds() -> tuple[int, ...]:
    """kitty gives a background process its control channel as an open file and names it in
    KITTY_LISTEN_ON as `fd:<number>`. `kitten @` needs that file too, so it is passed on."""
    channel = os.environ.get("KITTY_LISTEN_ON", "")
    return (int(channel[3:]),) if channel.startswith("fd:") and channel[3:].isdigit() else ()


def _run(args: list[str]) -> str:
    """Run one kitty remote-control command; return what it prints. RuntimeError if it fails."""
    if _inside is not None:
        boss, window = _inside
        try:
            out = boss.call_remote_control(window, tuple(args))
        except (Exception, SystemExit) as e:
            # Same wording as the subprocess path, so callers can match on either.
            raise RuntimeError(f"kitten @ {' '.join(args[:2])} failed: {e}") from e
        return out if isinstance(out, str) else ""
    try:
        res = subprocess.run([kc.kitten_bin(), "@", *args], capture_output=True, text=True, pass_fds=_control_fds())
    except OSError as e:
        raise RuntimeError(f"kitten @ {' '.join(args[:2])} failed: {e}") from e
    if res.returncode != 0:
        raise RuntimeError(
            f"kitten @ {' '.join(args[:2])} failed: {res.stderr.strip() or res.stdout.strip()}"
        )
    return res.stdout


# ---- reading kitty state ------------------------------------------------------


def ls(match: str | None = None) -> list[dict[str, Any]]:
    return json.loads(_run(["ls", *([] if match is None else ["--match", match])]))


def self_window_id() -> int | None:
    """The kitty window this process is running in (the picker's own window, the self-test's)."""
    raw = os.environ.get("KITTY_WINDOW_ID", "")
    return int(raw) if raw.isdigit() else None


def config_dir() -> str:
    return os.environ.get("KITTY_CONFIG_DIRECTORY") or os.path.expanduser("~/.config/kitty")


def launch_picker_os_window() -> int:
    """cmd+n: a new OS window running the picker as its only window (no overlay).

    The picker drives kitty with `kitten @` from that window, so the window is granted
    remote control. Nothing else is: allow_remote_control is off in kitty.conf.
    """
    picker = os.path.join(config_dir(), "workspace_picker.py")
    run_picker = [kc.kitty_bin(), "+launch", picker, "--command", "select"]  # as in kitty.conf
    argv = ["launch", "--type=os-window", "--allow-remote-control", *run_picker]
    return int(_run(argv).strip())


def run_in_background(title: str, action: str, *args: object, control: bool = True) -> None:
    """Have kitty start workspace_action.py as a background process to run one action. Does not wait.

    For an action on a workspace of another machine, started from inside kitty: kitty must
    not wait for that machine. `title` heads the error window if the action fails. With
    control=False the process can neither drive kitty nor show an error; recording that a
    window closed needs neither.
    """
    grant = ["--allow-remote-control"] if control else []
    program = [kc.kitty_bin(), "+launch", os.path.join(config_dir(), "workspace_action.py")]
    _run(["launch", "--type=background", *grant, *program, json.dumps([title, action, *args])])


def _as_it_is(text: str) -> str:
    """`text` as one word for kitty's action parser, which would otherwise expand $NAME in
    it, and a ~ at its start. A $ is doubled. A ~ at the start gets a character of no width
    in front of it."""
    text = text.replace("$", "$$")
    return shlex.quote("\u200b" + text if text.startswith("~") else text)


def show_error(title: str, message: str) -> None:
    """Show a message in kitty's error window. For a program outside kitty's own process."""
    # `action` takes one word and splits it again.
    _run(["action", f"show_error {_as_it_is(title)} {_as_it_is(message)}"])


# ---- single operations --------------------------------------------------------


def launch(kind: str, cmd: list[str], **kw: Any) -> int:
    """Launch a kitty window or tab running `cmd`. Returns the new kitty window id."""
    return int(_run(kc.launch_argv(kind=kind, cmd=cmd, **kw)).strip())


def run_close(kitty_win_id: int) -> None:
    """Close a window. Already gone is fine: killing its zmx session closes it too."""
    try:
        _run(kc.close_argv(kitty_win_id))
    except RuntimeError as e:
        if "No matching windows" not in str(e):
            raise


def run_set_tab_title(kitty_win_id: int, title: str) -> None:
    args = ["set-tab-title", "--match", kc.tab_match(kitty_win_id)]
    if title.startswith("-"):
        args.append("--")
    args.append(title)
    _run(args)


def run_focus_workspace(ws_id: str, host_address: str | None = None) -> None:
    _run(kc.focus_argv(ws_id, host_address))


def run_focus_window(kitty_win_id: int) -> None:
    _run(kc.focus_window_argv(kitty_win_id))


# ---- opening workspaces -------------------------------------------------------


def _launch_win(
    ws: Workspace,
    tab_label: str,
    win: Window,
    kind: str,
    match: str | None,
    location: str | None = None,
    host: Host = LOCAL,
) -> int:
    """Launch one stored window as a zmx attach in kitty, tag it, and mark it open."""
    title = tab_label if kind in ("os-window", "tab") else None
    command, cwd = host.attach_command(win.id, win.cwd)
    kid = launch(
        kind,
        command,
        match=match,
        location=location,
        cwd=cwd,
        tab_title=title,
        user_vars=kc.workspace_vars(ws.id, win.id, host.address),
    )
    set_state(ws, win.id, STATE_OPEN)
    return kid


def _mark_detached(ws_id: str, win_id: str, host: Host) -> None:
    """Undo the mark of a window that was recorded as open and then did not open."""
    with host.exclusive():
        ws = storage.load(ws_id, host)
        if ws is not None and set_state(ws, win_id, STATE_DETACHED):
            storage.save(ws, host)


def reattach_window(ws_id: str, win_id: str, host: Host = LOCAL) -> str:
    """Put one detached window back in its workspace's open OS window. The workspace is stored on `host`.

    It goes beside a window of its own tab if one is open, otherwise as a new tab.
    Only works for a workspace that is open somewhere (the workspace list, or Remote hosts, opens a closed one).
    A workspace on another machine: the caller has connected to `host` and checked its zmx.
    """
    state = ls()
    open_map = kc.open_window_map(state, ws_id, host.address)
    if not open_map:
        raise RuntimeError("the workspace isn't open; open it first")
    if win_id in open_map:
        raise RuntimeError("that window is already open")
    with host.exclusive():
        ws = storage.load(ws_id, host)
        if ws is None:
            raise KeyError(ws_id)
        found = ops.find_window(ws, win_id)
        if found is None:
            raise KeyError(win_id)
        tab, win = found
        set_state(ws, win_id, STATE_OPEN)
        storage.save(ws, host)
    # kitty is called only now, without the lock (Host.exclusive).
    beside = [open_map[w.id] for w in tab.windows if w.id in open_map]
    try:
        if beside:
            _launch_win(ws, tab.label, win, "window", kc.tab_match(beside[0]), location=win.placement or "vsplit", host=host)
        else:
            _launch_win(ws, tab.label, win, "tab", kc.tab_match(next(iter(open_map.values()))), host=host)
    except Exception:
        with contextlib.suppress(Exception):  # the launch's own error is the one to report
            _mark_detached(ws_id, win_id, host)
        raise
    return "reattached"


def open_workspace(
    ws: Workspace,
    anchor: int | None,
    close_anchor: bool = False,
    new_os_window: bool = False,
    close_window: int | None = None,
    host: Host = LOCAL,
) -> str:
    """Open `ws`, which is stored on `host`. Returns 'opened' or 'focused'.

    - Already open somewhere: focus it. Its detached windows are not restored here;
      use reattach_window to bring one back.
    - Otherwise open its tabs in the anchor's OS window (or a new OS window when
      new_os_window is set, used by startup restore). If the anchor belonged to
      another workspace, that workspace is switched out: its windows are marked
      detached and closed (zmx sessions keep running). The anchor is closed last,
      because the picker overlay runs over it.
    - close_anchor: the anchor is the picker's own window (cmd+n), an empty placeholder;
      it is closed once something has opened in its place.
    - A workspace on another machine: the caller has connected to `host` and checked its zmx.
    """
    state = ls()
    if not any(tab.windows for tab in ws.tabs):
        ops.add_window(ws, label="shell", cwd=None)  # emptied workspace: give it a shell

    existing = kc.windows_of_workspace(state, ws.id, host.address)
    if existing:
        if host.address is None and not any(
            (w.get("user_vars") or {}).get(kc.VAR_WORKSPACE) == ws.id
            and (w.get("user_vars") or {}).get(kc.VAR_HOST)
            for w in kc.windows(state)
        ):
            run_focus_workspace(ws.id)
        else:
            run_focus_window(existing[0]["id"])
        if close_anchor and anchor is not None:
            run_close(anchor)
        if close_window is not None:
            run_close(close_window)
        return "focused"

    if anchor is None and not new_os_window:
        raise RuntimeError("no window to open the workspace into")

    old_ws_id = kc.current_workspace_id(state, anchor) if anchor is not None else None
    old_host = (kc.window_var(state, anchor, kc.VAR_HOST) or None) if anchor is not None else None
    target_host = host.address or None
    # Only this OS window's windows of the old workspace (on the same host) are switched out.
    # Its windows in other OS windows, or twins on another host, are left alone.
    old_windows = (
        [
            w
            for w in kc.os_window_windows(state, anchor)
            if (w.get("user_vars") or {}).get(kc.VAR_WORKSPACE) == old_ws_id
            and ((w.get("user_vars") or {}).get(kc.VAR_HOST) or None) == old_host
        ]
        if old_ws_id and (old_ws_id != ws.id or old_host != target_host) and anchor is not None
        else []
    )

    launched = 0
    os_anchor: int | None = None
    for tab in ws.tabs:
        tab_anchor: int | None = None
        for win in tab.windows:
            if tab_anchor is None:
                if new_os_window and os_anchor is None:
                    kid = _launch_win(ws, tab.label, win, "os-window", None, host=host)
                    os_anchor = kid
                else:
                    target = os_anchor if os_anchor is not None else anchor
                    kid = _launch_win(ws, tab.label, win, "tab", kc.tab_match(target), host=host)
                tab_anchor = kid
            else:
                kid = _launch_win(
                    ws, tab.label, win, "window", kc.tab_match(tab_anchor), location=win.placement or "vsplit", host=host
                )
            launched += 1
    storage.save(ws, host)
    if host.address is None:
        storage.add_open_id(ws.id)  # for startup restore, which cannot log in to another machine

    if old_ws_id and old_windows:
        # A workspace of another machine is only closed here. The watcher sees each window
        # close and has it marked detached there, in the background.
        on_this_machine = old_host is None
        old: Workspace | None = None
        if on_this_machine:
            try:
                old = storage.load(old_ws_id)
            except storage.StoreError:
                # A damaged store file must not block switching away to another workspace;
                # leave the file untouched, remove it from _open.json, and close its windows.
                old = None
        if old is not None:
            for kw in old_windows:
                win_id = (kw.get("user_vars") or {}).get(kc.VAR_WINDOW)
                if win_id:
                    set_state(old, win_id, STATE_DETACHED)
            storage.save(old)
        if on_this_machine and len(old_windows) == len(kc.windows_of_workspace(state, old_ws_id, None)):
            storage.remove_open_id(old_ws_id)  # nothing of it is left open anywhere
        for kw in sorted(old_windows, key=lambda w: w.get("id") == anchor):
            run_close(kw["id"])
    # Only give up the placeholder once something actually opened in its place.
    if (
        close_anchor
        and launched
        and anchor is not None
        and not any(kw.get("id") == anchor for kw in old_windows)
    ):
        run_close(anchor)
    # close_window is the picker's own window. Closing it comes last: it ends the picker.
    if close_window is not None and launched:
        run_close(close_window)
    return "opened"
