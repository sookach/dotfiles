"""Pick one item from a list: fzf (fuzzy search, arrow keys) when installed, else a numbered prompt.

Pure helpers (fzf_args, parse_fzf_output) are separate from the process call so they can be
tested without fzf. See DESIGN.md.
"""

from __future__ import annotations

import itertools
import os
import shutil
import subprocess
import sys
import threading
from typing import Iterable

FZF_FALLBACK = "/opt/homebrew/bin/fzf"
PANEL_BORDER = ("--border=rounded", "--color=border:#b8b8b8")  # the color of the theme's text


def in_panel() -> bool:
    """Whether this runs in the floating panel, which has no frame of its own (panel-macos.conf)."""
    return os.environ.get("CTX_PANEL") == "1"


SHOW_CURSOR = "\033]12;#ffffff\033\\"  # the color of the theme's cursor
_cursor_waits = True  # until the first list or question of this program


def first_cursor(prompt: str | None) -> None:
    """In the panel, before the first list or question: make the cursor visible, after the prompt.

    With cursor_trail, kitty draws a streak when the cursor jumps from the corner to the prompt.
    So the panel opens with a cursor in the color of its background (panel-macos.conf), and
    panel_watcher.py puts it where the prompt will be: the streak is over, unseen, by now.
    fzf leaves the cursor there until it draws, if the alternate screen is on already.
    None: no fzf follows, so only show the cursor.
    """
    global _cursor_waits
    if in_panel() and _cursor_waits:
        _cursor_waits = False
        # Row 2, below the border. Two columns for the border and the space beside it.
        place = "" if prompt is None else f"\033[?1049h\033[2;{len(prompt) + 3}H"
        sys.stdout.write(place + SHOW_CURSOR)
        sys.stdout.flush()


def fzf_bin() -> str | None:
    found = shutil.which("fzf")
    if found:
        return found
    return FZF_FALLBACK if os.path.exists(FZF_FALLBACK) else None


def fzf_args(prompt: str, expect: tuple[str, ...] = (), header: str | None = None) -> list[str]:
    args = ["--prompt", prompt, "--layout", "reverse", "--height", "100%",
            "--delimiter", "\t", "--with-nth", "2.."]
    if expect:
        args += ["--expect", ",".join(expect)]
    if header:
        args += ["--header", header]
    if in_panel():
        # --no-clear: the list stays as it is until the panel closes. Otherwise fzf wipes it and
        # puts the cursor in the corner first, which shows for a moment (with cursor_trail, as a blip).
        args += [*PANEL_BORDER, "--no-clear"]
    return args


def say(message: str) -> None:
    """Print a message. In the panel, wipe the list first that fzf left on the screen."""
    first_cursor(None)
    if in_panel():
        print("\033[?1049l", end="")  # back from fzf's screen to the normal one
    print(message, flush=True)


def ask(prompt: str) -> str | None:
    """Ask for a line of text. "" for a blank answer, None if cancelled.

    In the panel fzf asks, as a list without items: that way the question has the border too.
    """
    fz = fzf_bin() if in_panel() else None
    if fz:
        argv = [fz, "--print-query", "--info=hidden", "--no-separator", *fzf_args(prompt)]
        first_cursor(prompt)
        done = subprocess.run(argv, input="", stdout=subprocess.PIPE, text=True)
        if done.returncode not in (0, 1):  # 1: nothing matched, which is so for every answer
            return None
        return done.stdout.split("\n", 1)[0].strip()
    first_cursor(None)
    try:
        return input(prompt).strip()
    except EOFError:
        return None


def parse_fzf_output(out: str, expect: tuple[str, ...] = ()) -> tuple[str | None, int | None]:
    """(key pressed or None, selected index or None). Items are fed as '<index>\\t<label>'."""
    lines = out.split("\n")
    key: str | None = None
    if expect:
        key = lines[0] or None
        lines = lines[1:]
    selected = lines[0] if lines and lines[0] else None
    if selected is None:
        return key, None
    return key, int(selected.split("\t", 1)[0])


def _one_line(label: str) -> str:
    """Flatten line breaks so one label cannot split into extra picker lines."""
    return " ".join(label.splitlines())


def _run_fed(argv: list[str], labels: Iterable[str]) -> tuple[int, str]:
    """Run fzf and hand it the labels one by one, as they come. Returns (exit status, output).

    The labels are read in a thread of their own. When the user is done before the last one has
    come, nobody waits for it: the thread ends with the program.
    """
    fzf = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)

    def feed() -> None:
        try:
            with fzf.stdin as rows:
                for i, label in enumerate(labels):
                    rows.write(f"{i}\t{_one_line(label)}\n")
                    rows.flush()
        except BrokenPipeError:
            pass  # fzf has ended

    threading.Thread(target=feed, daemon=True).start()
    out = fzf.stdout.read()
    return fzf.wait(), out


def choose(
    items: list[str],
    prompt: str,
    expect: tuple[str, ...] = (),
    header: str | None = None,
    more: Iterable[str] = (),
) -> tuple[str | None, int] | None:
    """Ask the user to pick one of `items`. Returns (key, index), or None if cancelled.

    `expect` lists keys that also end the pick (e.g. "ctrl-x"); the key is returned.
    `header` is a notice shown above the list. It cannot be picked.
    `more` gives further items, numbered on from `items`, that take time to find: fzf shows
    `items` at once and adds these as they come. The numbered prompt waits for all of them.
    """
    if not items:
        return None
    fz = fzf_bin()
    if fz:
        argv = [fz, *fzf_args(prompt, expect, header)]
        first_cursor(prompt)
        if more:
            status, out = _run_fed(argv, itertools.chain(items, more))
        else:
            feed = "\n".join(f"{i}\t{_one_line(label)}" for i, label in enumerate(items))
            res = subprocess.run(argv, input=feed, capture_output=True, text=True)
            status, out = res.returncode, res.stdout
        if status != 0:  # 1: no match, 130: cancelled
            return None
        key, index = parse_fzf_output(out, expect)
        return None if index is None else (key, index)

    first_cursor(None)
    items = [*items, *more]
    if header:
        print(header)
    for i, label in enumerate(items, start=1):
        print(f"  {i}. {_one_line(label)}")
    try:
        raw = input(f"\n{prompt}number (blank to cancel): ").strip()
    except EOFError:
        return None
    if not (raw.isascii() and raw.isdigit()):
        return None
    choice = int(raw)
    if not 1 <= choice <= len(items):
        return None
    return (None, choice - 1)
