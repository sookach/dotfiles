"""The picker's command menu: every workspace command, in one place. See DESIGN.md.

Each command is a function taking a UI and a Ctx. The UI (choose / ask / confirm / say) is
injected, so the logic is testable without a terminal. The real UI is default_ui().

Base menu commands: select, new_workspace, rename_workspace, kill_workspace, new_tab,
split_right, split_down, rename_tab, kill_window, close_workspace_window, detached, hosts.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from . import actions, hosts, storage
from . import kitty_remote as kr
from .choose import choose as terminal_choose
from .models import STATE_DETACHED, Workspace


@dataclass
class UI:
    choose: Callable  # (items, prompt, expect=(), header=None) -> (key, index) | None
    ask: Callable  # (prompt) -> str | None; "" for a blank answer, None if cancelled
    confirm: Callable  # (prompt) -> bool
    say: Callable  # (message) -> None


@dataclass
class Ctx:
    anchor: int | None  # the window the user came from
    self_id: int | None  # the picker's own window (closed when a command finishes)

    def require_anchor(self) -> int:
        if self.anchor is None:
            raise RuntimeError("no window to act on")
        return self.anchor


def default_ui() -> UI:
    def ask(prompt: str) -> str | None:
        try:
            return input(prompt).strip()
        except EOFError:
            return None

    def confirm(prompt: str) -> bool:
        return (ask(f"{prompt} [y/N] ") or "").lower() == "y"

    def say(message: str) -> None:
        print(message)

    return UI(choose=terminal_choose, ask=ask, confirm=confirm, say=say)


def ws_label(ws: Workspace) -> str:
    windows = [w for t in ws.tabs for w in t.windows]
    detached = sum(1 for w in windows if w.state == STATE_DETACHED)
    return f"{ws.label}  ({len(ws.tabs)} tabs, {len(windows)} windows, {detached} detached)"


def _skipped(problems: list[str]) -> str | None:
    """The notice shown above a workspace list when some store files could not be read."""
    return "\n".join(f"skipped {p}" for p in problems) or None


def _on(machine: hosts.Host) -> str:
    """' on <address>' for another machine and nothing for this one, for questions and messages."""
    return f" on {machine.address}" if machine.address else ""


def _pick_workspace(ui: UI, prompt: str, machine: hosts.Host) -> Workspace | None:
    workspaces, problems = storage.scan(machine)
    if not workspaces and problems:
        # A failure, so that the picker keeps its tab open until the message has been read.
        raise storage.StoreError("no readable workspaces.\n" + _skipped(problems))
    if not workspaces:
        ui.say(f"No workspaces{_on(machine)} yet.")
        return None
    picked = ui.choose([ws_label(w) for w in workspaces], prompt, header=_skipped(problems))
    return None if picked is None else workspaces[picked[1]]


# ---- workspace commands -------------------------------------------------------


def cmd_select(ui: UI, ctx: Ctx) -> None:
    workspaces, problems = storage.scan()
    picked = ui.choose(
        ["New workspace"] + [ws_label(w) for w in workspaces], "workspace> ", header=_skipped(problems)
    )
    if picked is None:
        return
    if picked[1] == 0:
        return cmd_new_workspace(ui, ctx)
    ws = workspaces[picked[1] - 1]
    result = kr.open_workspace(ws, ctx.anchor, close_window=ctx.self_id)
    ui.say(f"{result}: {ws.label}")


def cmd_new_workspace(ui: UI, ctx: Ctx) -> None:
    machine = _machine(ui)
    if machine is not None:
        _new_workspace(ui, ctx, machine)


def _where(ui: UI) -> hosts.Host | None:
    """Which machine a command is for; None if cancelled.

    Asked only when a remote host is saved. Otherwise it is this machine.
    """
    try:
        saved = hosts.saved()
    except ValueError as e:  # a damaged list of hosts must not stop a workspace on this machine
        ui.say(f"Remote hosts are not offered: {e}")
        return hosts.LOCAL
    if not saved:
        return hosts.LOCAL
    labels = sorted(saved, key=str.lower)
    picked = ui.choose(["This machine"] + [f"{label}  ({saved[label]})" for label in labels], "where> ")
    if picked is None:
        return None
    return hosts.LOCAL if picked[1] == 0 else hosts.Ssh(saved[labels[picked[1] - 1]])


def _machine(ui: UI) -> hosts.Host | None:
    """Which machine a command is for (_where), ready to be used; None if cancelled.

    Another machine is logged in to if need be, and asked whether its zmx can be run: finding
    out half way would leave a workspace deleted with its sessions still running. The rename
    needs no zmx and is stopped too; the message says where to name zmx for that machine.
    """
    machine = _where(ui)
    if machine is not None and machine.address:
        _connect(ui, machine)
        machine.check_zmx()
    return machine


def _new_workspace(ui: UI, ctx: Ctx, machine: hosts.Host) -> None:
    """Ask for a name, then create the workspace on `machine` and open it. The caller made the machine ready."""
    if not machine.address:
        machine.check_zmx()
    name = ui.ask("Workspace name (blank for a default): ")
    if name is None:
        return
    ws = actions.create_workspace(name or None, machine)
    result = kr.open_workspace(ws, ctx.anchor, close_window=ctx.self_id, host=machine)
    ui.say(f"{result}: {ws.label}")


def cmd_rename_workspace(ui: UI, ctx: Ctx) -> None:
    machine = _machine(ui)
    ws = _pick_workspace(ui, "rename> ", machine) if machine is not None else None
    if ws is None:
        return
    name = ui.ask(f"New name for '{ws.label}'{_on(machine)}: ")
    if name:
        actions.rename_workspace(ws.id, name, machine)
        ui.say(f"renamed to {name}")


def cmd_kill_workspace(ui: UI, ctx: Ctx) -> None:
    machine = _machine(ui)
    ws = _pick_workspace(ui, "kill> ", machine) if machine is not None else None
    if ws is None:
        return
    windows = sum(len(t.windows) for t in ws.tabs)
    if ui.confirm(f"Kill '{ws.label}'{_on(machine)} and end its {windows} zmx session(s)?"):
        actions.kill_workspace(ws.id, ctx.anchor, machine)


# ---- window and tab commands (act on the window the user came from) -------------


def cmd_new_tab(ui: UI, ctx: Ctx) -> None:
    actions.new_window(ctx.require_anchor(), where="tab")


def cmd_split_right(ui: UI, ctx: Ctx) -> None:
    actions.new_window(ctx.require_anchor(), where="vsplit")


def cmd_split_down(ui: UI, ctx: Ctx) -> None:
    actions.new_window(ctx.require_anchor(), where="hsplit")


def cmd_rename_tab(ui: UI, ctx: Ctx) -> None:
    name = ui.ask("Tab name: ")
    if name:
        actions.rename_tab(ctx.require_anchor(), name)


def cmd_kill_window(ui: UI, ctx: Ctx) -> None:
    actions.kill_window(ctx.require_anchor())


def cmd_close_workspace_window(ui: UI, ctx: Ctx) -> None:
    closed = actions.close_workspace_window(ctx.require_anchor())
    if closed == 0:
        ui.say("This window is not in a workspace.")


# ---- detached windows ---------------------------------------------------------


def cmd_detached(ui: UI, ctx: Ctx) -> None:
    machine = _machine(ui)
    if machine is None:
        return
    workspaces, problems = storage.scan(machine)
    items = actions.detached_windows(kr.ls(), machine, workspaces)
    if not items and problems:
        # A failure, so that the picker keeps its tab open until the message has been read.
        raise storage.StoreError("no detached windows in the readable workspaces.\n" + _skipped(problems))
    if not items:
        ui.say(f"No detached windows{_on(machine)}.")
        return
    labels = [
        f"{it['ws_label']} / {it['tab_label']} / {it['win_id']}"
        + ("" if it["ws_open"] else "  [workspace closed]")
        for it in items
    ]
    picked = ui.choose(labels, "detached> ", expect=("ctrl-x", "f3"), header=_skipped(problems))
    if picked is None:
        return
    key, index = picked
    if key == "f3":
        if ui.confirm(f"End the zmx sessions of all {len(items)} detached window(s){_on(machine)}?"):
            _prune_all(ui, items, machine)
        return
    it = items[index]
    if key == "ctrl-x":
        if ui.confirm(f"End the zmx session for {it['win_id']}{_on(machine)}?"):
            actions.prune_window(it["ws_id"], it["win_id"], machine)
            ui.say("pruned")
        return
    if not it["ws_open"]:
        how = "Open it from Remote hosts first" if machine.address else "Select it first"
        ui.say(f"'{it['ws_label']}' isn't open. {how}, then reattach.")
        return
    kr.reattach_window(it["ws_id"], it["win_id"], machine)
    ui.say(f"reattached into {it['ws_label']}")


def _prune_all(ui: UI, items: list[dict], machine: hosts.Host) -> None:
    failed = []
    for it in items:
        try:
            actions.prune_window(it["ws_id"], it["win_id"], machine)
        except Exception as e:
            failed.append(f"{it['win_id']}: {e}")
    ui.say(f"pruned {len(items) - len(failed)} of {len(items)}")
    for line in failed:
        ui.say(f"  failed {line}")
    if failed:
        # A failure, so that the picker keeps its tab open until the lines above have been read.
        raise RuntimeError(f"{len(failed)} of {len(items)} could not be pruned")


# ---- workspaces on other machines ---------------------------------------------
#
# A remote host can be added and connected to, and workspaces on it can be created and opened.
# Rename workspace, Kill workspace and Detached windows (above) ask which machine they are for,
# once a host is saved (DESIGN.md, Remote hosts).


def cmd_hosts(ui: UI, ctx: Ctx) -> None:
    saved = hosts.saved()
    labels = sorted(saved, key=str.lower)
    machines = [hosts.Ssh(saved[label]) for label in labels]
    lines = [
        f"{label}  ({m.address}, {'connected' if m.connected() else 'not connected'})"
        for label, m in zip(labels, machines)
    ]
    picked = ui.choose(
        ["Add a host"] + lines,
        "host> ",
        expect=("ctrl-x",),
        header="Enter: connect and list workspaces. ctrl-x: forget the host.",
    )
    if picked is None:
        return
    key, index = picked
    if index == 0:
        if key is None:  # ctrl-x on this row forgets nothing
            _add_host(ui, ctx)
        return
    label, machine = labels[index - 1], machines[index - 1]
    if key == "ctrl-x":
        if ui.confirm(f"Forget '{label}'? Its workspaces stay on {machine.address}."):
            machine.disconnect()
            hosts.remove(label)
        return
    _remote_workspaces(ui, ctx, label, machine)


def _add_host(ui: UI, ctx: Ctx) -> None:
    label = ui.ask("Name for the host (for example: devbox): ")
    if not label:
        return
    address = ui.ask("Its ssh address (what you type after `ssh`): ")
    if not address:
        return
    hosts.add(label, address)
    _remote_workspaces(ui, ctx, label, hosts.Ssh(address))


def _connect(ui: UI, machine: hosts.Ssh) -> None:
    """Log in to a remote host, unless its shared connection is open already and the host answers on it."""
    if machine.connected():
        try:
            if machine.answers():
                return
        except hosts.HostError:
            if machine.connected():
                raise  # open, and something else is wrong: the host allows no more sessions, say
            # ssh closed it just now. Log in.
        else:
            # Its network went, and ssh has not noticed yet: only a new login helps. Every window
            # on the old connection then waits, and attaches again once the new one is open. So
            # this is asked first: a host that is only slow has a connection that works.
            waited = f"{machine.address} has not answered for {hosts.ANSWER_TIMEOUT:.0f} seconds."
            if not ui.confirm(f"{waited} Close its connection and log in again?"):
                raise hosts.NoAnswer(f"{machine.address}: no answer. Its connection was left open.")
            machine.disconnect()
    # The one place that logs in. The picker has a terminal, so ssh can ask for a
    # password or a security-key touch here, where the user sees it.
    ui.say(f"Connecting to {machine.address}. Your security key may ask for a touch. ctrl+c gives up.")
    if not machine.connect():
        raise hosts.HostError(f"could not connect to {machine.address}")


def _remote_workspaces(ui: UI, ctx: Ctx, label: str, machine: hosts.Ssh) -> None:
    """The workspaces stored on a remote host: open one, or start a new one there."""
    _connect(ui, machine)
    workspaces, problems = storage.scan(machine)
    picked = ui.choose(
        [f"New workspace on {label}"] + [ws_label(w) for w in workspaces], f"{label}> ", header=_skipped(problems)
    )
    if picked is None:
        return
    machine.check_zmx()  # a window whose zmx is missing closes the moment it opens
    if picked[1] == 0:
        return _new_workspace(ui, ctx, machine)
    ws = workspaces[picked[1] - 1]
    result = kr.open_workspace(ws, ctx.anchor, close_window=ctx.self_id, host=machine)
    ui.say(f"{result}: {ws.label}")


# ---- the menu -----------------------------------------------------------------

COMMANDS: dict[str, tuple[str, Callable[[UI, Ctx], None]]] = {
    "select": ("Select workspace", cmd_select),
    "new_workspace": ("New workspace", cmd_new_workspace),
    "rename_workspace": ("Rename workspace", cmd_rename_workspace),
    "kill_workspace": ("Kill workspace", cmd_kill_workspace),
    "new_tab": ("New tab", cmd_new_tab),
    "split_right": ("Split right", cmd_split_right),
    "split_down": ("Split down", cmd_split_down),
    "rename_tab": ("Rename tab", cmd_rename_tab),
    "kill_window": ("Kill this window", cmd_kill_window),
    "close_workspace_window": ("Close workspace window", cmd_close_workspace_window),
    "detached": ("Detached windows (reattach or prune)", cmd_detached),
    "hosts": ("Remote hosts (add, connect, open workspaces)", cmd_hosts),
}
BASE_MENU = [
    "select",
    "new_workspace",
    "rename_workspace",
    "kill_workspace",
    "new_tab",
    "split_right",
    "split_down",
    "rename_tab",
    "kill_window",
    "close_workspace_window",
    "detached",
    "hosts",
]


def run(command: str | None, ctx: Ctx, ui: UI) -> bool:
    """Run one command, or the base menu when `command` is None. Returns False on a failure."""
    try:
        if command is None:
            picked = ui.choose([COMMANDS[c][0] for c in BASE_MENU], "command> ")
            if picked is None:
                return True
            command = BASE_MENU[picked[1]]
        if command not in COMMANDS:
            ui.say(f"Unknown command {command!r}. Known: {', '.join(COMMANDS)}.")
            return False
        COMMANDS[command][1](ui, ctx)
        return True
    except Exception as e:
        ui.say(f"Failed: {e}")
        return False
