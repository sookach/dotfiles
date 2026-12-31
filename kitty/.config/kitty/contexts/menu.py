"""The picker's command menu: every context command, in one place. See DESIGN.md.

Each command is a function taking a UI and a Caller. The UI (choose / ask / confirm / say) is
injected, so the logic is testable without a terminal. The real UI is default_ui().

Base menu commands: select, new_context, rename_context, kill_context, new_tab,
split_right, split_down, rename_tab, kill_window, close_context_window, detached, hosts.
"""

from __future__ import annotations

import queue
import threading
from dataclasses import dataclass
from typing import Callable, Iterator

from . import actions, hosts, storage
from . import kitty_remote as kr
from .choose import choose as terminal_choose
from .models import STATE_DETACHED, Context


@dataclass
class UI:
    choose: Callable  # (items, prompt, expect=(), header=None, more=()) -> (key, index) | None
    ask: Callable  # (prompt) -> str | None; "" for a blank answer, None if cancelled
    confirm: Callable  # (prompt) -> bool
    say: Callable  # (message) -> None


@dataclass
class Caller:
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


def ctx_label(ctx: Context) -> str:
    windows = [w for t in ctx.tabs for w in t.windows]
    detached = sum(1 for w in windows if w.state == STATE_DETACHED)
    return f"{ctx.label}  ({len(ctx.tabs)} tabs, {len(windows)} windows, {detached} detached)"


def _skipped(problems: list[str]) -> str | None:
    """The notice shown above a context list when some store files could not be read."""
    return "\n".join(f"skipped {p}" for p in problems) or None


def _on(machine: hosts.Host) -> str:
    """' on <address>' for another machine and nothing for this one, for questions and messages."""
    return f" on {machine.address}" if machine.address else ""


def _pick_context(ui: UI, prompt: str, machine: hosts.Host) -> Context | None:
    contexts, problems = storage.scan(machine)
    if not contexts and problems:
        # A failure, so that the picker keeps its tab open until the message has been read.
        raise storage.StoreError("no readable contexts.\n" + _skipped(problems))
    if not contexts:
        ui.say(f"No contexts{_on(machine)} yet.")
        return None
    picked = ui.choose([ctx_label(w) for w in contexts], prompt, header=_skipped(problems))
    return None if picked is None else contexts[picked[1]]


# ---- context commands -------------------------------------------------------


def cmd_select(ui: UI, caller: Caller) -> None:
    """Every context, this machine's first and then those of each remote host, to open one.

    Once a host is saved each row starts with the machine it is on: the search finds that too,
    and it still says where a context lives when the search has left only a few rows. This
    machine's rows are there at once; a host's are added when it has answered.
    """
    contexts, problems = storage.scan()
    try:
        saved = hosts.saved()
    except ValueError as e:  # a damaged list of hosts must not stop a context on this machine
        saved = {}
        problems = [*problems, f"the remote hosts: {e}"]
    width = max(map(len, ["local", *saved]))

    def row(machine: str, text: str) -> str:
        return f"{machine:<{width}}  {text}" if saved else text

    # What each row does, in the order of the rows.
    on_pick: list[Callable[[], None]] = [
        lambda: cmd_new_context(ui, caller),
        lambda: _add_host(ui, caller),
        *(lambda ctx=ctx: _open(ui, caller, ctx) for ctx in contexts),
    ]

    def remote_rows() -> Iterator[str]:
        for label, address, found, note in _contexts_on_hosts(saved):
            machine = hosts.Ssh(address)
            for ctx in found:
                on_pick.append(lambda ctx=ctx, machine=machine: _open_remote(ui, caller, ctx, machine))
                yield row(label, ctx_label(ctx))
            if note:
                on_pick.append(lambda label=label, machine=machine: _remote_contexts(ui, caller, label, machine))
                yield row(label, note)

    picked = ui.choose(
        ["New context", "Add remote host", *(row("local", ctx_label(w)) for w in contexts)],
        "context> ",
        header=_skipped(problems),
        more=remote_rows() if saved else (),
    )
    if picked is not None:
        on_pick[picked[1]]()


def _contexts_on_hosts(saved: dict[str, str]) -> Iterator[tuple[str, str, list[Context], str | None]]:
    """(name, address, contexts, note) of each saved host, by name. See _look_at_host.

    All hosts are asked at the same time. Daemon threads: leaving the picker must not wait for
    a host that does not answer.
    """
    waiting = []
    for label in sorted(saved, key=str.lower):
        answer: queue.SimpleQueue = queue.SimpleQueue()
        threading.Thread(target=lambda a=saved[label], q=answer: q.put(_look_at_host(a)), daemon=True).start()
        waiting.append((label, answer))
    for label, answer in waiting:
        yield (label, saved[label], *answer.get())


def _look_at_host(address: str) -> tuple[list[Context], str | None]:
    """The contexts on a host, and what else to say about it. Never raises, and never logs in.

    The note becomes a row that leads to the host's own list (_remote_contexts), which logs in
    if need be, names damaged files, and can start a context there.
    """
    try:
        machine = hosts.Ssh(address, timeout=hosts.ANSWER_TIMEOUT)
        if not machine.connected():
            return [], "[not connected: Enter logs in]"
        contexts, problems = storage.scan(machine)
    except hosts.NoAnswer:
        return [], "[no answer: Enter tries again]"
    except Exception as e:
        return [], f"[{e}]"
    if problems:
        return contexts, f"[{len(problems)} damaged file(s) skipped: Enter names them]"
    return contexts, None if contexts else "[no contexts: Enter starts one]"


def _open(ui: UI, caller: Caller, ctx: Context) -> None:
    result = kr.open_context(ctx, caller.anchor, close_window=caller.self_id)
    ui.say(f"{result}: {ctx.label}")


def _open_remote(ui: UI, caller: Caller, ctx: Context, machine: hosts.Ssh) -> None:
    machine.check_zmx()  # a window whose zmx is missing closes the moment it opens
    result = kr.open_context(ctx, caller.anchor, close_window=caller.self_id, host=machine)
    ui.say(f"{result}: {ctx.label}")


def cmd_new_context(ui: UI, caller: Caller) -> None:
    machine = _machine(ui)
    if machine is not None:
        _new_context(ui, caller, machine)


def _where(ui: UI) -> hosts.Host | None:
    """Which machine a command is for; None if cancelled.

    Asked only when a remote host is saved. Otherwise it is this machine.
    """
    try:
        saved = hosts.saved()
    except ValueError as e:  # a damaged list of hosts must not stop a context on this machine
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
    out half way would leave a context deleted with its sessions still running. The rename
    needs no zmx and is stopped too; the message says where to name zmx for that machine.
    """
    machine = _where(ui)
    if machine is not None and machine.address:
        _connect(ui, machine)
        machine.check_zmx()
    return machine


def _new_context(ui: UI, caller: Caller, machine: hosts.Host) -> None:
    """Ask for a name, then create the context on `machine` and open it. The caller made the machine ready."""
    if not machine.address:
        machine.check_zmx()
    name = ui.ask("Context name (blank for a default): ")
    if name is None:
        return
    ctx = actions.create_context(name or None, machine)
    result = kr.open_context(ctx, caller.anchor, close_window=caller.self_id, host=machine)
    ui.say(f"{result}: {ctx.label}")


def cmd_rename_context(ui: UI, caller: Caller) -> None:
    machine = _machine(ui)
    ctx = _pick_context(ui, "rename> ", machine) if machine is not None else None
    if ctx is None:
        return
    name = ui.ask(f"New name for '{ctx.label}'{_on(machine)}: ")
    if name:
        actions.rename_context(ctx.id, name, machine)
        ui.say(f"renamed to {name}")


def cmd_kill_context(ui: UI, caller: Caller) -> None:
    machine = _machine(ui)
    ctx = _pick_context(ui, "kill> ", machine) if machine is not None else None
    if ctx is None:
        return
    windows = sum(len(t.windows) for t in ctx.tabs)
    if ui.confirm(f"Kill '{ctx.label}'{_on(machine)} and end its {windows} zmx session(s)?"):
        actions.kill_context(ctx.id, caller.anchor, machine)


# ---- window and tab commands (act on the window the user came from) -------------


def cmd_new_tab(ui: UI, caller: Caller) -> None:
    actions.new_window(caller.require_anchor(), where="tab")


def cmd_split_right(ui: UI, caller: Caller) -> None:
    actions.new_window(caller.require_anchor(), where="vsplit")


def cmd_split_down(ui: UI, caller: Caller) -> None:
    actions.new_window(caller.require_anchor(), where="hsplit")


def cmd_rename_tab(ui: UI, caller: Caller) -> None:
    name = ui.ask("Tab name: ")
    if name:
        actions.rename_tab(caller.require_anchor(), name)


def cmd_kill_window(ui: UI, caller: Caller) -> None:
    actions.kill_window(caller.require_anchor())


def cmd_close_context_window(ui: UI, caller: Caller) -> None:
    closed = actions.close_context_window(caller.require_anchor())
    if closed == 0:
        ui.say("This window is not in a context.")


# ---- detached windows ---------------------------------------------------------


def cmd_detached(ui: UI, caller: Caller) -> None:
    machine = _machine(ui)
    if machine is None:
        return
    contexts, problems = storage.scan(machine)
    items = actions.detached_windows(kr.ls(), machine, contexts)
    if not items and problems:
        # A failure, so that the picker keeps its tab open until the message has been read.
        raise storage.StoreError("no detached windows in the readable contexts.\n" + _skipped(problems))
    if not items:
        ui.say(f"No detached windows{_on(machine)}.")
        return
    labels = [
        f"{it['ctx_label']} / {it['tab_label']} / {it['win_id']}"
        + ("" if it["ctx_open"] else "  [context closed]")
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
            actions.prune_window(it["ctx_id"], it["win_id"], machine)
            ui.say("pruned")
        return
    if not it["ctx_open"]:
        how = "Open it from Remote hosts first" if machine.address else "Select it first"
        ui.say(f"'{it['ctx_label']}' isn't open. {how}, then reattach.")
        return
    kr.reattach_window(it["ctx_id"], it["win_id"], machine)
    ui.say(f"reattached into {it['ctx_label']}")


def _prune_all(ui: UI, items: list[dict], machine: hosts.Host) -> None:
    failed = []
    for it in items:
        try:
            actions.prune_window(it["ctx_id"], it["win_id"], machine)
        except Exception as e:
            failed.append(f"{it['win_id']}: {e}")
    ui.say(f"pruned {len(items) - len(failed)} of {len(items)}")
    for line in failed:
        ui.say(f"  failed {line}")
    if failed:
        # A failure, so that the picker keeps its tab open until the lines above have been read.
        raise RuntimeError(f"{len(failed)} of {len(items)} could not be pruned")


# ---- contexts on other machines ---------------------------------------------
#
# A remote host can be added and connected to, and contexts on it can be created and opened.
# Rename context, Kill context and Detached windows (above) ask which machine they are for,
# once a host is saved (DESIGN.md, Remote hosts).


def cmd_hosts(ui: UI, caller: Caller) -> None:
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
        header="Enter: connect and list contexts. ctrl-x: forget the host.",
    )
    if picked is None:
        return
    key, index = picked
    if index == 0:
        if key is None:  # ctrl-x on this row forgets nothing
            _add_host(ui, caller)
        return
    label, machine = labels[index - 1], machines[index - 1]
    if key == "ctrl-x":
        if ui.confirm(f"Forget '{label}'? Its contexts stay on {machine.address}."):
            machine.disconnect()
            hosts.remove(label)
        return
    _remote_contexts(ui, caller, label, machine)


def _add_host(ui: UI, caller: Caller) -> None:
    label = ui.ask("Name for the host (for example: devbox): ")
    if not label:
        return
    address = ui.ask("Its ssh address (what you type after `ssh`): ")
    if not address:
        return
    hosts.add(label, address)
    _remote_contexts(ui, caller, label, hosts.Ssh(address))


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


def _remote_contexts(ui: UI, caller: Caller, label: str, machine: hosts.Ssh) -> None:
    """The contexts stored on a remote host: open one, or start a new one there."""
    _connect(ui, machine)
    contexts, problems = storage.scan(machine)
    picked = ui.choose(
        [f"New context on {label}"] + [ctx_label(w) for w in contexts], f"{label}> ", header=_skipped(problems)
    )
    if picked is None:
        return
    if picked[1] == 0:
        machine.check_zmx()
        return _new_context(ui, caller, machine)
    _open_remote(ui, caller, contexts[picked[1] - 1], machine)


# ---- the menu -----------------------------------------------------------------

COMMANDS: dict[str, tuple[str, Callable[[UI, Caller], None]]] = {
    "select": ("Select context", cmd_select),
    "new_context": ("New context", cmd_new_context),
    "rename_context": ("Rename context", cmd_rename_context),
    "kill_context": ("Kill context", cmd_kill_context),
    "new_tab": ("New tab", cmd_new_tab),
    "split_right": ("Split right", cmd_split_right),
    "split_down": ("Split down", cmd_split_down),
    "rename_tab": ("Rename tab", cmd_rename_tab),
    "kill_window": ("Kill this window", cmd_kill_window),
    "close_context_window": ("Close context window", cmd_close_context_window),
    "detached": ("Detached windows (reattach or prune)", cmd_detached),
    "hosts": ("Remote hosts (add, connect, open contexts)", cmd_hosts),
}
BASE_MENU = [
    "select",
    "new_context",
    "rename_context",
    "kill_context",
    "new_tab",
    "split_right",
    "split_down",
    "rename_tab",
    "kill_window",
    "close_context_window",
    "detached",
    "hosts",
]


def run(command: str | None, caller: Caller, ui: UI) -> bool:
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
        COMMANDS[command][1](ui, caller)
        return True
    except Exception as e:
        ui.say(f"Failed: {e}")
        return False
