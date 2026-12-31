"""Pick one item from a list: fzf (fuzzy search, arrow keys) when installed, else a numbered prompt.

Pure helpers (fzf_args, parse_fzf_output) are separate from the process call so they can be
tested without fzf. See DESIGN.md.
"""

from __future__ import annotations

import itertools
import os
import shutil
import subprocess
import threading
from typing import Iterable

FZF_FALLBACK = "/opt/homebrew/bin/fzf"
PANEL_BORDER = ("--border=rounded", "--color=border:#b8b8b8")  # the color of the theme's text


def in_panel() -> bool:
    """Whether this runs in the floating panel, which has no frame of its own (panel-macos.conf)."""
    return os.environ.get("CTX_PANEL") == "1"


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
        args += PANEL_BORDER
    return args


def ask(prompt: str) -> str | None:
    """Ask for a line of text. "" for a blank answer, None if cancelled.

    In the panel fzf asks, as a list without items: that way the question has the border too.
    """
    fz = fzf_bin() if in_panel() else None
    if fz:
        argv = [fz, "--print-query", "--info=hidden", "--no-separator", *fzf_args(prompt)]
        done = subprocess.run(argv, input="", stdout=subprocess.PIPE, text=True)
        if done.returncode not in (0, 1):  # 1: nothing matched, which is so for every answer
            return None
        return done.stdout.split("\n", 1)[0].strip()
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
