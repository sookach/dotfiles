"""Live self-test for kitty-contexts. Start it with ctrl+s, w, t.

That mapping launches it in a tab that is allowed to control kitty (--allow-remote-control).
Run from an ordinary window it stops at the first check, because allow_remote_control is off.

It creates throwaway contexts in the real store, drives the real flows against this
kitty, checks each result, and removes everything it made (even on failure).
It uses the real store on purpose: the watcher runs inside kitty and writes to the
real store, so an isolated store would hide the check that matters most.
Those checks are for this machine. Where the picker asks which machine a command is for
(it does once a remote host is saved), the self-test answers "This machine".

Afterwards it offers to test each saved remote host whose connection is open: the same life
of a context, on that host. It asks first, and it never logs in: a login may want a touch
of the security key. A host that is not connected is named as not tested.

Two kinds of step (DESIGN.md, "Control path"):
- most steps call the contexts package from this window, as the picker does;
- the "kittens" and "picker" steps have kitty run the real kitten files, as a key press does.

Needs the watcher loaded (kitty.conf `watcher context_watcher.py`) for the detach step.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import termios
import time

_HERE = os.environ.get("KITTY_CONFIG_DIRECTORY") or os.path.expanduser("~/.config/kitty")
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from contexts import actions, hosts, kitty_cmd as kc, kitty_remote as kr, ops, storage  # noqa: E402
from contexts.hosts import LOCAL  # noqa: E402
from contexts.kitten_util import quiet  # noqa: E402
from contexts.models import STATE_DETACHED, STATE_OPEN  # noqa: E402

RESULTS: list[tuple[str, bool]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, bool(ok)))
    suffix = "" if ok or not detail else f"   ({detail})"
    print(f"{'PASS' if ok else 'FAIL'}  {name}{suffix}")


def wait_for(pred, timeout: float = 8.0) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.25)
    return bool(pred())


def ctx_windows(ctx_id: str) -> list[dict]:
    return kc.windows_of_context(kr.ls(), ctx_id)


def local_sessions() -> set[str]:
    """The names of the zmx sessions running on this machine.

    HostError if they cannot be listed: taken for "none are running", that would make a
    check that sessions have ended pass. (zmx lists nothing and succeeds when there are none.)
    """
    done = subprocess.run(LOCAL.zmx_argv("list", "--short"), capture_output=True, text=True, timeout=30)
    if done.returncode != 0:
        why = (done.stderr.strip().splitlines() or [f"status {done.returncode}"])[-1]
        raise hosts.HostError(f"this machine: the zmx sessions could not be listed: {why}")
    return set(done.stdout.split())


def zmx_alive(win_id: str) -> bool:
    return win_id in local_sessions()


def store_states(ctx_id: str) -> list[str]:
    ctx = storage.load(ctx_id)
    return [w.state for t in ctx.tabs for w in t.windows] if ctx else []


TAB_MOVE_LIMIT = 100  # most times the tab-targeting step will move its filler window to line the ids up


def where(kitty_win_id: int | None) -> tuple[int, int, str]:
    """(OS window id, tab id, tab title) of the tab holding a kitty window; zeros if it is gone."""
    for osw in kr.ls():
        for tab in osw.get("tabs", []):
            if any(w.get("id") == kitty_win_id for w in tab.get("windows", [])):
                return osw["id"], tab["id"], tab.get("title", "")
    return 0, 0, ""


def new_context_window(ctx_id: str, source: int, placement: str) -> int | None:
    """Run new_window from `source`; the kitty id of the window it added, or None."""
    before = {w["id"] for w in ctx_windows(ctx_id)}
    actions.new_window(source, where=placement)
    added = [w["id"] for w in ctx_windows(ctx_id) if w["id"] not in before]
    return added[0] if added else None


def filler_tab(me: int) -> int:
    """A plain tab in the self-test's own OS window, running `sleep`; returns its window id.

    The match is written out rather than taken from kitty_cmd, so the setup does not depend
    on the code under test.
    """
    return int(kr._run(["launch", "--type=tab", "--dont-take-focus", "--match", f"window_id:{me}", "sleep", "600"]).strip())


def tab_with_id(wanted: int, me: int, fillers: list[int]) -> str:
    """Make a tab whose id is `wanted`, in the self-test's OS window. Returns "" or why it could not.

    Tab ids trail window ids. Moving a window to a new tab uses up a tab id and no window id,
    so a filler window is moved until the next tab id is `wanted`. Windows opened are added to `fillers`.
    """
    fillers.append(filler_tab(me))
    tab_id = where(fillers[-1])[1]
    if tab_id == wanted:
        return ""
    moves = wanted - tab_id - 1
    if moves < 0:
        return f"tab ids are already past {wanted} (at {tab_id})"
    if moves > TAB_MOVE_LIMIT:
        return f"tab ids are {moves + 1} behind window {wanted}"
    for _ in range(moves):
        kr._run(["detach-window", "--match", f"id:{fillers[0]}", "--target-tab", "new"])
    fillers.append(filler_tab(me))
    tab_id = where(fillers[-1])[1]
    return "" if tab_id == wanted else f"wanted tab id {wanted}, got {tab_id}"


def check_tab_targeting(ctx_id: str, first: int, me: int | None) -> None:
    """A split, a tab rename and a new tab must act on the tab holding the window they start from.

    kitty reads `--match id:N` on `launch` and `set-tab-title` as tab N before window N, so
    these checks only mean something while another tab's id equals the source window's id.
    This step makes such a tab in the self-test's own OS window, and skips if it cannot.
    Everything it opens is removed again, so the context is back to its first window.
    """
    made: list[int] = []  # context windows added here
    fillers: list[int] = []  # plain windows added here
    try:
        source = new_context_window(ctx_id, first, "vsplit")
        if source is None:
            check("tab targeting: source split appears", False)
            return
        made.append(source)
        try:
            why = "the self-test is not running in a kitty window" if me is None else tab_with_id(source, me, fillers)
        except RuntimeError as e:
            why = str(e)
        if why:
            print(f"SKIP  tab targeting: {why}. Restart kitty and run the self-test again to cover it.")
            return
        clash = fillers[-1]  # the window in the tab whose id equals `source`
        home_os_window, home_tab, _ = where(source)

        split = new_context_window(ctx_id, source, "vsplit")
        if split is not None:
            made.append(split)
        check("tab targeting: a split opens in its source window's tab", where(split)[1] == home_tab,
              f"source window {source} is in tab {home_tab}, the split opened in tab {where(split)[1]}")

        actions.rename_tab(source, "selftest-tab")
        check("tab targeting: a rename changes its source window's tab",
              where(source)[2] == "selftest-tab" and where(clash)[2] != "selftest-tab",
              f"source tab title {where(source)[2]!r}, tab {source} title {where(clash)[2]!r}")

        tab = new_context_window(ctx_id, source, "tab")
        if tab is not None:
            made.append(tab)
        check("tab targeting: a new tab opens in its source window's OS window", where(tab)[0] == home_os_window,
              f"source window {source} is in OS window {home_os_window}, the tab opened in OS window {where(tab)[0]}")
    finally:
        for kid in reversed(made):
            try:
                actions.kill_window(kid)
            except Exception as e:
                print(f"tab targeting: could not remove window {kid}: {e}")
        for kid in fillers:
            try:
                kr.run_close(kid)
            except Exception as e:
                print(f"tab targeting: could not close window {kid}: {e}")
        check("tab targeting: cleanup leaves the context's first window", wait_for(lambda: len(ctx_windows(ctx_id)) == 1),
              f"have {len(ctx_windows(ctx_id))}")


def all_window_ids() -> set[int]:
    return {w["id"] for w in kc.windows(kr.ls())}


def run_kitten(name: str, *args: str, on: int) -> None:
    """Have kitty run a kitten file on window `on`, as the key mapping `kitten <name> <args>` does."""
    kr._run(["kitten", "--match", f"id:{on}", name, *args])


def new_window_showing(before: set[int], *texts: str) -> int | None:
    """Wait for a window that was not in `before` and shows one of `texts`; its kitty id, or None."""
    found: list[int] = []

    def look() -> bool:
        for kid in sorted(all_window_ids() - before):
            try:
                shown = kr._run(["get-text", "--match", f"id:{kid}"])
                if any(text in shown for text in texts):
                    found.append(kid)
                    return True
            except RuntimeError:
                pass  # closed while we looked
        return False

    return found[0] if wait_for(look) else None


def window_text(kitty_win_id: int) -> str:
    """What a window shows now; empty if it has closed."""
    try:
        return kr._run(["get-text", "--match", f"id:{kitty_win_id}"])
    except RuntimeError:
        return ""


def type_into(kitty_win_id: int, text: str) -> None:
    kr._run(["send-text", "--match", f"id:{kitty_win_id}", text + "\r"])


def pick_entry(picker: int, text: str) -> bool:
    """Choose the list entry that starts with `text` in a picker window. False if it cannot be singled out.

    Never by position: the list also holds the user's real contexts, in an order this test
    does not control. With fzf, `text` is typed as the search and Enter is pressed only once
    fzf's counter shows exactly one entry left (a spinner stands before it while rows still
    come). With the numbered prompt, the number printed beside the entry is typed.
    """
    shown = window_text(picker)
    if "number (blank to cancel)" in shown:
        numbers = [m.group(1) for m in re.finditer(r"^\s*(\d+)\. (.*)$", shown, re.M) if m.group(2).startswith(text)]
        if len(numbers) != 1:
            return False
        type_into(picker, numbers[0])
        return True
    kr._run(["send-text", "--match", f"id:{picker}", text])
    if not wait_for(lambda: re.search(r"^\W*1/\d+\b", window_text(picker), re.M) is not None, timeout=4.0):
        return False
    type_into(picker, "")  # Enter
    return True


def on_this_machine(picker: int, then: str) -> bool:
    """Wait until a picker window shows `then`. False if it never does.

    With a remote host saved, the picker first asks which machine the command is for
    ("where>"). This answers "This machine": the self-test never contacts another machine.
    """
    if not wait_for(lambda: then in window_text(picker) or "where>" in window_text(picker)):
        return False
    if then in window_text(picker):
        return True
    return pick_entry(picker, "This machine") and wait_for(lambda: then in window_text(picker))


def close_new_windows(before: set[int]) -> None:
    """Close whatever a failed step left open (an unanswered prompt, a picker)."""
    for kid in sorted(all_window_ids() - before):
        try:
            kr.run_close(kid)
        except RuntimeError as e:
            print(f"could not close window {kid}: {e}")


def stored(ctx_id: str):
    ctx = storage.load(ctx_id)
    if ctx is None:
        raise RuntimeError(f"context {ctx_id} is gone from the store")
    return ctx


def check_kittens() -> None:
    """Every key-bound kitten, run by kitty on a context of its own.

    The no_ui kittens run inside kitty. The two rename kittens ask in an overlay window,
    which this step answers by typing into it. The context is killed at the end.
    """
    ctx = actions.create_context(f"selftest-kittens-{os.getpid()}")
    try:
        kr.open_context(ctx, anchor=None, new_os_window=True)
        if not wait_for(lambda: len(ctx_windows(ctx.id)) == 1):
            check("kittens: context opens", False, f"have {len(ctx_windows(ctx.id))} windows")
            return
        first = ctx_windows(ctx.id)[0]["id"]
        home_os_window, home_tab, _ = where(first)

        run_kitten("new_window.py", "vsplit", on=first)
        check("kittens: new_window.py vsplit adds a window", wait_for(lambda: len(ctx_windows(ctx.id)) == 2),
              f"have {len(ctx_windows(ctx.id))}")
        split = next((w["id"] for w in ctx_windows(ctx.id) if w["id"] != first), None)
        check("kittens: the split is in the same tab and saved there",
              where(split)[1] == home_tab and [len(t.windows) for t in stored(ctx.id).tabs] == [2],
              f"tab {where(split)[1]} vs {home_tab}; stored tabs {[len(t.windows) for t in stored(ctx.id).tabs]}")
        if split is None:
            return  # already failed above; the remaining steps need the split

        run_kitten("new_window.py", on=first)
        check("kittens: new_window.py adds a tab", wait_for(lambda: len(ctx_windows(ctx.id)) == 3),
              f"have {len(ctx_windows(ctx.id))}")
        tab = next((w["id"] for w in ctx_windows(ctx.id) if w["id"] not in (first, split)), None)
        check("kittens: the tab is in the same OS window and saved as a second tab",
              where(tab)[0] == home_os_window and where(tab)[1] != home_tab
              and [len(t.windows) for t in stored(ctx.id).tabs] == [2, 1],
              f"OS window {where(tab)[0]} vs {home_os_window}; stored tabs {[len(t.windows) for t in stored(ctx.id).tabs]}")

        for kitten, prompt, name, done in (
            ("context_tab_rename.py", "Tab name:", "selftest-tab-name",
             lambda: where(first)[2] == "selftest-tab-name" and stored(ctx.id).tabs[0].label == "selftest-tab-name"),
            ("context_rename.py", "New context name:", f"selftest-renamed-{os.getpid()}",
             lambda: stored(ctx.id).label == f"selftest-renamed-{os.getpid()}"),
        ):
            before = all_window_ids()
            run_kitten(kitten, on=first)
            asking = new_window_showing(before, prompt)
            if asking is not None:
                type_into(asking, name)
            check(f"kittens: {kitten} asks for a name and applies it", asking is not None and wait_for(done),
                  "no prompt appeared" if asking is None else "the name was not applied")
            close_new_windows(before)

        split_session = (ctx_window_vars(split) or {}).get(kc.VAR_WINDOW, "")
        run_kitten("window_kill.py", on=split)
        check("kittens: window_kill.py closes the window and removes it from the store",
              wait_for(lambda: len(ctx_windows(ctx.id)) == 2 and [len(t.windows) for t in stored(ctx.id).tabs] == [1, 1]),
              f"have {len(ctx_windows(ctx.id))} windows; stored tabs {[len(t.windows) for t in stored(ctx.id).tabs]}")
        check("kittens: window_kill.py ends the zmx session", bool(split_session) and wait_for(lambda: not zmx_alive(split_session)),
              f"session {split_session!r}")

        before = {w["id"] for w in ctx_windows(ctx.id)}
        run_kitten("new_window.py", "vsplit", on=first)
        wait_for(lambda: len(ctx_windows(ctx.id)) == 3)
        left = next((w["id"] for w in ctx_windows(ctx.id) if w["id"] not in before), None)
        time.sleep(hosts.SHELL_LEFT_SECONDS + 1)  # a shell that ends sooner counts as one that could not start
        if left is not None:
            type_into(left, "exit")
        check("a window whose shell was left with `exit` is removed from the store",
              left is not None and wait_for(lambda: len(ctx_windows(ctx.id)) == 2 and [len(t.windows) for t in stored(ctx.id).tabs] == [1, 1]),
              f"have {len(ctx_windows(ctx.id))} windows; stored tabs {[len(t.windows) for t in stored(ctx.id).tabs]}")

        run_kitten("close_context_window.py", on=first)
        check("kittens: close_context_window.py closes the context's windows",
              wait_for(lambda: not ctx_windows(ctx.id)), f"have {len(ctx_windows(ctx.id))}")
        check("kittens: close_context_window.py leaves them detached in the store",
              wait_for(lambda: store_states(ctx.id) == [STATE_DETACHED, STATE_DETACHED]), str(store_states(ctx.id)))
    finally:
        if storage.load(ctx.id) is not None:
            actions.kill_context(ctx.id, anchor=None)


def ctx_window_vars(kitty_win_id: int | None) -> dict | None:
    for w in kc.windows(kr.ls()):
        if w.get("id") == kitty_win_id:
            return w.get("user_vars") or {}
    return None


def check_picker(me: int) -> None:
    """cmd+n: new_context_window.py opens the picker in its own OS window; make a context with it.

    This is the check that the picker's window may control kitty while ordinary windows may not.
    """
    label = f"selftest-picker-{os.getpid()}"
    before = all_window_ids()
    made = None
    try:
        run_kitten("new_context_window.py", on=me)
        # fzf shows the prompt "context> "; the numbered fallback asks for a number.
        picker = new_window_showing(before, "context>")
        check("picker: cmd+n opens the picker in a new OS window", picker is not None and where(picker)[0] != where(me)[0],
              "no picker appeared" if picker is None else "it opened in the self-test's OS window")
        if picker is None:
            return
        asked = pick_entry(picker, "New context") and on_this_machine(picker, "Context name")
        if asked:
            type_into(picker, label)

        def opened() -> bool:
            nonlocal made
            made = next((w for w in storage.list_all() if w.label == label), None)
            return made is not None and len(ctx_windows(made.id)) == 1 and picker not in all_window_ids()

        check("picker: choosing New context opens it and the picker closes", asked and wait_for(opened),
              "the picker never asked for a name" if not asked else f"context made: {made is not None}")
    finally:
        made = made or next((w for w in storage.list_all() if w.label == label), None)
        if made is not None:
            actions.kill_context(made.id, anchor=None)
        close_new_windows(before)


def check_error_message(me: int) -> None:
    """A key-bound kitten that cannot do its job says why in kitty's error window, in plain words.

    The self-test's own window is not in a context, so close_context_window.py must refuse it.
    """
    message = "This window is not in a context."
    before = all_window_ids()
    try:
        run_kitten("close_context_window.py", on=me)
        shown = new_window_showing(before, message)
        text = kr._run(["get-text", "--match", f"id:{shown}"]) if shown is not None else ""
        # kitty adds "Press e to see detailed traceback" when the message was raised from inside an except block.
        check("errors: a kitten that cannot act shows a plain message", shown is not None and "traceback" not in text.lower(),
              "no error window appeared" if shown is None else "the error window offers a Python traceback")
    finally:
        close_new_windows(before)


def check_picker_commands() -> None:
    """All four `ctx_*` aliases that kitty.conf maps to keys, run by kitty the way the key runs them.

    ctrl+s, w, k (ctx_kill_context): kills a throwaway context through the picker.
    cmd+shift+p (ctx_menu): the command menu opens.
    cmd+k (ctx_open_context): the context list opens. It reads the list of each host that is
    connected already, and logs in to none.
    ctrl+s, w, h (ctx_hosts): the list of remote hosts opens. Nothing is picked, so no host is contacted.

    The kill list holds every real context too. The throwaway is chosen by its label, never
    by its position (pick_entry), and "y" is typed only when the question names that label.
    """
    label = f"selftest-kill-{os.getpid()}"
    question = f"Kill '{label}'"
    ctx = actions.create_context(label)
    session = ctx.tabs[0].windows[0].id
    before = all_window_ids()
    try:
        kr.open_context(ctx, anchor=None, new_os_window=True)
        if not wait_for(lambda: len(ctx_windows(ctx.id)) == 1):
            check("picker commands: the throwaway context opens", False, f"have {len(ctx_windows(ctx.id))} windows")
            return
        opened = all_window_ids()
        kr._run(["action", "ctx_kill_context"])
        picker = new_window_showing(opened, "kill>", "where>")
        listed = picker is not None and on_this_machine(picker, "kill>")
        check("picker commands: ctx_kill_context opens the kill list", listed, "no kill list appeared")
        if not listed:
            return
        asked = pick_entry(picker, label) and wait_for(lambda: question in window_text(picker))
        if asked:
            type_into(picker, "y")
        killed = asked and wait_for(lambda: storage.load(ctx.id) is None and not ctx_windows(ctx.id) and not zmx_alive(session))
        check("picker commands: killing a context ends its session, closes its window and deletes it", killed,
              "could not single out the throwaway context in the kill list, so nothing was confirmed" if not asked
              else f"stored: {storage.load(ctx.id) is not None}, windows: {len(ctx_windows(ctx.id))}, session alive: {zmx_alive(session)}")

        close_new_windows(before)
        kr._run(["action", "ctx_menu"])
        menu = new_window_showing(before, "command>")
        check("picker commands: ctx_menu opens the command menu", menu is not None, "no menu appeared")

        close_new_windows(before)
        kr._run(["action", "ctx_open_context"])
        ctx_list = new_window_showing(before, "context>")
        check("picker commands: ctx_open_context opens the context list", ctx_list is not None, "no context list appeared")

        close_new_windows(before)
        kr._run(["action", "ctx_hosts"])
        host_list = new_window_showing(before, "host>")
        check("picker commands: ctx_hosts opens the list of remote hosts", host_list is not None, "no host list appeared")
    finally:
        if storage.load(ctx.id) is not None:
            actions.kill_context(ctx.id, anchor=None)
        close_new_windows(before)


def check_plain_window_is_refused() -> None:
    """An ordinary window must not be able to control kitty. Runs `kitten @ ls` in one and reads its exit code."""
    code = kr._run(["launch", "--type=tab", "--dont-take-focus", "--wait-for-child-to-exit", kc.kitten_bin(), "@", "ls"]).strip()
    check("remote control: an ordinary window is refused", code not in ("", "0"),
          "it was allowed: allow_remote_control is still on in this kitty; restart kitty to apply kitty.conf")


def run() -> int | None:
    """The checks for this machine. Returns this window's kitty id, or None if the window
    cannot control kitty: nothing else can be checked then."""
    me = kr.self_window_id()
    try:
        kr.ls()
        reachable = me is not None
    except RuntimeError:
        reachable = False
    check("this window can control kitty", reachable,
          "start the self-test with ctrl+s, w, t; its tab is launched with --allow-remote-control")
    if not reachable:
        return None
    try:
        LOCAL.zmx_argv()
        no_zmx = ""
    except OSError as e:  # not on PATH, or contexts/config.json is wrong
        no_zmx = str(e)
    check("zmx can be found", not no_zmx, no_zmx)
    if no_zmx:
        return me
    check_plain_window_is_refused()
    check_error_message(me)
    check_kittens()
    check_picker(me)
    check_picker_commands()

    ctx = actions.create_context()
    ops.rename(ctx, f"selftest-{os.getpid()}")
    storage.save(ctx)
    try:
        # 1. open: tabs appear in this OS window, tagged with user variables
        result = kr.open_context(ctx, anchor=None, new_os_window=True)
        check("open: returns 'opened'", result == "opened", result)
        opened = wait_for(lambda: len(ctx_windows(ctx.id)) >= 1)
        check("open: windows appear with kitty_context user var", opened)
        open_windows = ctx_windows(ctx.id) if opened else []
        if not open_windows:
            return me
        first = open_windows[0]["id"]
        check("open: store marks the window open", store_states(ctx.id) == [STATE_OPEN], str(store_states(ctx.id)))

        # 1b. tab targeting: actions land in the source window's tab even when another tab shares its id
        check_tab_targeting(ctx.id, first, me)

        # 2. split and tab from the open window (ctrl+s v, cmd+t)
        actions.new_window(first, where="vsplit")
        actions.new_window(first, where="tab")
        check("split+tab: three windows in the context", wait_for(lambda: len(ctx_windows(ctx.id)) == 3),
              f"have {len(ctx_windows(ctx.id))}")

        # 3. detach: closing a window (cmd+w) must mark it detached via the watcher
        open_windows = ctx_windows(ctx.id)
        if not open_windows:
            return me
        target = open_windows[-1]
        target_win = target["user_vars"]["kitty_window"]
        kr.run_close(target["id"])
        check("detach: watcher marks the closed window detached",
              wait_for(lambda: STATE_DETACHED in store_states(ctx.id)),
              f"states={store_states(ctx.id)}")
        check("detach: zmx session survives the window closing", zmx_alive(target_win))

        # 4. opening a context that is open only focuses it; reattaching brings the detached window back
        result = kr.open_context(storage.load(ctx.id), anchor=None, new_os_window=True)
        check("open of an open context: returns 'focused'", result == "focused", result)
        check("open of an open context: restores nothing", len(ctx_windows(ctx.id)) == 2,
              f"have {len(ctx_windows(ctx.id))}")
        result = kr.reattach_window(ctx.id, target_win)
        check("reattach: returns 'reattached'", result == "reattached", result)
        check("reattach: the chosen window is back", wait_for(lambda: len(ctx_windows(ctx.id)) == 3))

        # 5. close context window (cmd+shift+w): detaches all, leaves the store entry
        open_windows = ctx_windows(ctx.id)
        if not open_windows:
            return me
        anchor_win = open_windows[0]["id"]
        closed = actions.close_context_window(anchor_win)
        check("close context window: closes the context's three windows", closed == 3, f"closed={closed}")
        check("close context window: all detached in store",
              wait_for(lambda: store_states(ctx.id) and all(s == STATE_DETACHED for s in store_states(ctx.id))),
              str(store_states(ctx.id)))
        check("close context window: context kept in store", storage.load(ctx.id) is not None)

        # 6. reopen, then kill: zmx sessions end, windows close, store entry deleted
        before_kill = storage.load(ctx.id)
        kr.open_context(before_kill, anchor=None, new_os_window=True)
        check("reopen after close: three windows", wait_for(lambda: len(ctx_windows(ctx.id)) == 3))
        ids = list(dict.fromkeys([
            *([w.id for t in before_kill.tabs for w in t.windows] if before_kill else []),
            *(w["user_vars"]["kitty_window"] for w in ctx_windows(ctx.id)),
        ]))
        n = actions.kill_context(ctx.id, anchor=me)
        check("kill: reports three windows", n == 3, f"n={n}")
        check("kill: kitty windows closed", wait_for(lambda: not ctx_windows(ctx.id)))
        check("kill: zmx sessions ended", bool(ids) and wait_for(lambda: not any(zmx_alive(i) for i in ids)))
        check("kill: store entry deleted", storage.load(ctx.id) is None)
    finally:
        # Cleanup, whatever happened above.
        if storage.load(ctx.id) is not None:
            try:
                actions.kill_context(ctx.id, anchor=me)
                print("cleanup: killed leftover selftest context")
            except Exception as e:
                print(f"cleanup failed, remove by hand: {ctx.id} ({e})")
    return me


# ---- a remote host ---------------------------------------------------------------------------

REMOTE_WAIT = 15.0  # seconds: a step on another machine is a round trip or two, and a background process


def remote_hosts(ask) -> list[tuple[str, hosts.Ssh]]:
    """The saved remote hosts to test too: (name, host) for each one that is connected and that the user agrees to.

    `ask(question)` returns what the user typed. Only "y" agrees.
    A host that is not connected is not asked about, and is not logged in to: the login may
    want a touch of the security key, and a self-test must not ask for that. It is named,
    so that it is clear what was not tested.
    """
    try:
        saved = hosts.saved()
    except ValueError as e:
        print(f"\nRemote hosts are not tested: {e}")
        return []
    chosen = []
    for label in sorted(saved, key=str.lower):
        machine = hosts.Ssh(saved[label])
        if not machine.connected():
            print(f"\nRemote host '{label}' ({machine.address}) is not connected, so it is not tested.")
            print("To test it too: connect to it with ctrl+s, w, h, then run this again.")
            continue
        question = f"\nAlso test the remote host '{label}' ({machine.address})? It makes a throwaway context there and removes it. [y/N] "
        if ask(question).strip().lower() == "y":
            chosen.append((label, machine))
    return chosen


def remote_sessions(host: hosts.Ssh) -> set[str]:
    """The names of the zmx sessions running on a host.

    HostError if they cannot be listed: taken for "none are running", that would make a
    check that sessions have ended pass. (zmx lists nothing and succeeds when there are none.)
    """
    done = subprocess.run(host.zmx_argv("list", "--short"), capture_output=True, text=True, timeout=30)
    if done.returncode != 0:
        why = (done.stderr.strip().splitlines() or [f"status {done.returncode}"])[-1]
        raise hosts.HostError(f"{host.address}: the zmx sessions could not be listed: {why}")
    return set(done.stdout.split())


def remote_windows(ctx_id: str, address: str) -> list[dict]:
    """The kitty windows of a context on the host at `address`."""
    return kc.windows_of_context(kr.ls(), ctx_id, address)


def check_remote(label: str, host: hosts.Ssh, me: int) -> None:
    """The life of a context on a remote host whose connection is open: create, open, split, close, reattach, kill.

    The split is made by the key-bound kitten, so kitty hands the work to a background
    process, as it does for a key pressed in a remote window. The rest calls the contexts
    package from this window, as the picker does. Everything made on the host is removed again.
    """
    say = f"remote {label}: "
    answers = host.answers()
    check(say + "the host answers on its open connection", answers, f"no answer in {hosts.ANSWER_TIMEOUT:.0f} seconds")
    if not answers:
        return
    try:
        host.check_zmx()
        missing = ""
    except OSError as e:
        missing = str(e)
    check(say + "zmx can be run there", not missing, missing)
    if missing:
        return

    def there():  # the context as its machine's store holds it now
        stored = storage.load(ctx.id, host)
        if stored is not None:
            for tab in stored.tabs:
                for win in tab.windows:
                    if win.id and win.id not in started:
                        started.append(win.id)
        return stored

    def tab_counts() -> list[int] | None:
        stored = there()
        return [len(t.windows) for t in stored.tabs] if stored else None

    def states() -> list[str]:
        stored = there()
        return [w.state for t in stored.tabs for w in t.windows] if stored else []

    def windows() -> list[dict]:
        return remote_windows(ctx.id, host.address)

    def running(*names: str) -> bool:  # whether all of these zmx sessions run on the host
        return set(names) <= remote_sessions(host)

    def ended(*names: str) -> bool:
        return not set(names) & remote_sessions(host)

    ctx = actions.create_context(f"selftest-remote-{os.getpid()}", host)
    # Every session opened here, for the cleanup. Seeded with the context's initial window
    # before open_context() runs, so cleanup still knows it if the connection drops between
    # launching the window and saving the store entry.
    started: list[str] = [w.id for t in ctx.tabs for w in t.windows]
    try:
        result = kr.open_context(ctx, anchor=None, new_os_window=True, host=host)
        opened = result == "opened" and wait_for(lambda: len(windows()) == 1, REMOTE_WAIT)
        check(say + "a new context opens in a window that carries the host", opened, f"{result}; windows: {len(windows())}")
        if not opened:
            return
        first = windows()[0]
        first_session = first["user_vars"][kc.VAR_WINDOW]
        if first_session not in started:
            started.append(first_session)
        check(say + "it is stored on the host, marked open, and not on this machine",
              states() == [STATE_OPEN] and storage.load(ctx.id) is None, f"there: {states()}; here: {storage.load(ctx.id) is not None}")
        check(say + "its zmx session runs on the host", wait_for(lambda: running(first_session), REMOTE_WAIT), f"session {first_session}")

        run_kitten("new_window.py", "vsplit", on=first["id"])
        split_opened = wait_for(lambda: len(windows()) == 2, REMOTE_WAIT)
        for w in windows():
            name = (w.get("user_vars") or {}).get(kc.VAR_WINDOW)
            if w["id"] != first["id"] and name and name not in started:
                started.append(name)
        split_made = split_opened and wait_for(lambda: tab_counts() == [2], REMOTE_WAIT)
        detail = "" if split_made else f"windows: {len(windows())}; stored tabs: {tab_counts()}"
        check(say + "the split key adds a window and records it on the host, in the background", split_made, detail)
        if not split_made:
            return
        split = next(w for w in windows() if w["id"] != first["id"])
        split_session = split["user_vars"][kc.VAR_WINDOW]
        # Before the window is closed: closing it sooner could end ssh before the session exists.
        check(say + "the split's zmx session runs on the host", wait_for(lambda: running(split_session), REMOTE_WAIT), f"session {split_session}")

        kr.run_close(split["id"])
        check(say + "closing a window marks it detached on the host", wait_for(lambda: states() == [STATE_OPEN, STATE_DETACHED], REMOTE_WAIT), str(states()))
        check(say + "its zmx session survives the window closing", running(split_session), f"session {split_session}")
        listed = [it["win_id"] for it in actions.detached_windows(kr.ls(), host) if it["ctx_id"] == ctx.id]
        check(say + "the host's detached list shows that window", listed == [split_session], str(listed))
        kr.reattach_window(ctx.id, split_session, host)
        check(say + "reattaching brings it back", wait_for(lambda: len(windows()) == 2 and states() == [STATE_OPEN, STATE_OPEN], REMOTE_WAIT),
              f"windows: {len(windows())}; states: {states()}")

        killed = actions.kill_context(ctx.id, me, host)
        gone = wait_for(lambda: not windows() and there() is None and ended(first_session, split_session), REMOTE_WAIT)
        check(say + "kill closes its windows here, ends its sessions there and deletes it there", killed == 2 and gone,
              f"killed={killed}; windows: {len(windows())}; stored: {there() is not None}")
    finally:
        # Cleanup, whatever happened above. Three steps, each tried even if the one before
        # failed: with the connection gone the first two cannot work, and the windows that
        # wait here can still be closed.
        try:
            for w in windows():
                name = (w.get("user_vars") or {}).get(kc.VAR_WINDOW)
                if name and name not in started:
                    started.append(name)
        except Exception:
            pass
        try:
            if there() is not None:
                actions.kill_context(ctx.id, me, host)
                print(f"cleanup: killed the leftover selftest context on {host.address}")
        except Exception as e:
            print(f"cleanup failed on {host.address}, remove by hand: the context {ctx.id} ({e})")
        try:
            # Any session that survived killing the context (an unrecorded split, or a kill that failed).
            left = sorted(set(started) & remote_sessions(host))
        except Exception as e:
            if started:
                print(f"cleanup failed on {host.address}, end by hand there: zmx kill {' '.join(started)} ({e})")
        else:
            ended_count = 0
            failed: list[str] = []
            reasons: list[str] = []
            for name in left:
                try:
                    done = subprocess.run(host.zmx_argv("kill", name), capture_output=True, text=True, timeout=30)
                    if done.returncode != 0:
                        why = (done.stderr.strip().splitlines() or [f"status {done.returncode}"])[-1]
                        failed.append(name)
                        reasons.append(why)
                    else:
                        ended_count += 1
                except Exception as e:
                    failed.append(name)
                    reasons.append(str(e))
            if ended_count:
                print(f"cleanup: ended {ended_count} leftover zmx session(s) on {host.address}")
            if failed:
                why = "; ".join(dict.fromkeys(reasons))
                print(f"cleanup failed on {host.address}, end by hand there: zmx kill {' '.join(failed)} ({why})")
        for w in windows():
            try:
                kr.run_close(w["id"])
                print("cleanup: closed a leftover window of the selftest context")
            except Exception as e:
                print(f"cleanup failed, close by hand: kitty window {w['id']} ({e})")


def ask(question: str) -> str:
    """What the user types in answer to a question; nothing when there is nobody to type.

    Keys typed before the question was on the screen are dropped first: the checks before
    it run for a while, and a "y" typed meanwhile must not agree to something unseen.
    """
    try:
        fd = sys.stdin.fileno()
        # Only the process group that holds a terminal may change it: any other is stopped when it tries.
        if os.tcgetpgrp(fd) == os.getpgrp():
            termios.tcflush(fd, termios.TCIFLUSH)
    except (termios.error, OSError, ValueError):
        pass  # not a terminal: nothing was typed ahead
    try:
        return input(question)
    except EOFError:
        return ""


def main(args: list[str]) -> str:
    try:
        me = run()
        if me is not None:
            for label, machine in remote_hosts(ask):
                try:
                    check_remote(label, machine, me)
                except Exception as e:  # the connection went meanwhile, say; the other hosts are still tested
                    check(f"remote {label}: its checks ran to completion", False, repr(e))
    except Exception as e:
        check("selftest ran to completion", False, repr(e))
    passed = sum(ok for _, ok in RESULTS)
    print(f"\n{passed}/{len(RESULTS)} checks passed")
    if passed != len(RESULTS):
        print("Failed checks above. Paste this output to the developer.")
    ask("\nPress Enter to close.")  # an Enter typed while the checks ran does not close the tab unread
    return ""


main = quiet(main)


if __name__ == "__main__":
    main(sys.argv[1:])
