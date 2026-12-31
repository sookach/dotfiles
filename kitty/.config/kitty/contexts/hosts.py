"""Where a context lives: the machine that runs its zmx sessions and keeps its store files.

Everything that depends on that machine goes through a Host: reading and writing store
files (storage.py) and the command line for zmx. There are two kinds:

- Local, the machine kitty runs on.
- Ssh, another machine, reached through one shared ssh connection. Contexts there can be
  listed, created, opened, changed and deleted.

This module also keeps the list of remote hosts the user has added (on this machine), and
reads config.json, where the user can say which zmx program each machine has.

Pure Python, no kitty imports: the watcher loads this inside kitty's process. See DESIGN.md.
"""

from __future__ import annotations

import base64
import contextlib
import fcntl
import hashlib
import json
import os
import re
import secrets
import shlex
import shutil
import signal
import socket
import subprocess
import tempfile
import termios
import time
from pathlib import Path
from typing import Iterator, Protocol, Union

DEFAULT_STORE_DIR = "~/.local/share/kitty-contexts"
OLD_STORE_DIR = "~/.local/share/kitty-workspaces"  # copied once, by _IMPORT_SCRIPT
SSH_FALLBACK = "/usr/bin/ssh"
LOCAL_LOCK_TIMEOUT = 2.0  # seconds to wait for the lock of this machine's store; kitty may be frozen meanwhile
LOCAL_LOCK_POLL = 0.01  # seconds between two looks at that lock
LOCAL_SH = "/bin/sh"  # this machine's sh, for the few lines a remote window runs around its ssh
# The user's settings, beside this file, so that one copy in a dotfiles repository serves every
# machine. Optional. Read on every use: a change needs no restart of kitty. Beside the real
# file: a config directory may link to each file of the repository on its own.
CONFIG_FILE = Path(__file__).resolve().with_name("config.json")

# What reading one file gave: its text, or the error that reading it raised.
ReadResult = Union[str, OSError, ValueError]


# What a zmx session runs: the user's login shell, as zmx would by itself, and after it a word
# to kitty when the shell was left (`exit`, ctrl+d). zmx's own client ends with status 0 for
# that, for a detach, for `zmx kill` and for a zmx that died, so it cannot tell them apart.
# The word is a user variable of the kitty window, which the watcher reads when the window
# closes. It is not sent when
# - the shell was ended by a hangup, a kill or a termination signal (129, 137, 143);
# - the terminal has gone, as it has when zmx dies first;
# - the shell lasted less than SHELL_LEFT_SECONDS: one that cannot start must not empty the
#   context that is being opened.
# The trap keeps ctrl+c, pressed while the shell starts, from ending this script; the shell
# itself is not affected by it.
# One line, and no single quotes or doubled backslashes: it also goes through the login shell
# of another machine (Ssh._attach_argv).
_SESSION_SCRIPT = (
    'trap : INT; s=$(date +%s); "${{SHELL:-/bin/sh}}" -l; c=$?; '
    "case $c in 129|137|143) exit $c ;; esac; "
    "[ -t 1 ] && [ $(( $(date +%s) - s )) -ge {least} ] && "
    'printf "\\033]1337;SetUserVar={name}={value}\\007"; exit $c'
)
SHELL_LEFT_SECONDS = 2
VAR_EXITED = "kitty_exited"  # that user variable: the window's own id, once its shell was left


def session_command(win_id: str) -> list[str]:
    """What `zmx attach <win_id>` runs if it has to create the session. zmx ignores it for a
    session that is running."""
    value = base64.b64encode(win_id.encode()).decode()  # the form kitty wants it in
    return ["/bin/sh", "-c", _SESSION_SCRIPT.format(least=SHELL_LEFT_SECONDS, name=VAR_EXITED, value=value)]


class HostError(OSError):
    """The machine itself could not be used: not connected, unreachable, it gave a reply that
    makes no sense, or its zmx program cannot be found. It says nothing about any one store
    file, so callers must not treat it as a missing or damaged file."""


class NoAnswer(HostError):
    """The shared connection is open, and the machine did not answer in time."""


def _table(value: object, *allowed: str) -> dict:
    """`value` as a JSON object. ValueError if it is not one, or holds a key that is not allowed."""
    if not isinstance(value, dict):
        raise ValueError(f"expected an object, found {value!r}")
    unknown = sorted(set(value) - set(allowed)) if allowed else []
    if unknown:
        raise ValueError(f"unknown key {unknown[0]!r}")
    return value


def configured_zmx(machine: str) -> str | None:
    """The zmx program config.json names for a machine, or None if it names none.

        {"zmxPath": {"default": "/opt/homebrew/bin/zmx",
                     "hosts": {"build.example.com": "~/opt/bin/zmx"}}}

    "hosts" is looked up by the machine's host name (what `hostname` prints there); a machine
    it does not list gets "default". Every part is optional, and so is the file.

    HostError naming the file if it cannot be read or is not in this form. A setting that is
    wrong is reported, not skipped: otherwise another zmx would run without anyone noticing.
    """
    try:
        with CONFIG_FILE.open(encoding="utf-8") as f:
            config = json.load(f)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        raise HostError(f"{CONFIG_FILE}: {type(e).__name__}: {e}") from e
    try:
        setting = _table(_table(config, "zmxPath").get("zmxPath", {}), "default", "hosts")
        per_machine = _table(setting.get("hosts", {}))
        for path in [*per_machine.values(), *([setting["default"]] if "default" in setting else [])]:
            if not isinstance(path, str) or not path:
                raise ValueError(f"a zmx path must be text, found {path!r}")
    except ValueError as e:
        raise HostError(f"{CONFIG_FILE}: {e}") from e
    return per_machine.get(machine, setting.get("default"))


class Host(Protocol):
    """What the package needs from the machine a context lives on.

    The file operations are relative to that machine's store directory and take a bare file
    name such as `ctx-7f3a1c2b.json`, never a path. They raise OSError on failure:
    FileNotFoundError when the file is not there, HostError when the machine cannot be used.
    Callers decide what a failure means.
    """

    address: str | None  # what follows `ssh` to reach it; None for the machine kitty runs on

    def read(self, name: str) -> str:
        """The text of one store file. UnicodeDecodeError (a ValueError) if it cannot be decoded."""

    def read_many(self, pattern: str) -> list[tuple[str, ReadResult]]:
        """Every store file whose name matches a glob pattern, sorted by name.

        Each file comes with its text, or with the error that reading it raised, so one bad
        file does not hide the others. Empty when the store directory does not exist.
        """

    def write(self, name: str, text: str) -> None:
        """Replace one store file, creating the directory if needed.

        Atomic: readers see the old text or the new text, never part of a file.
        """

    def delete(self, name: str) -> bool:
        """Remove one store file. False if it was not there."""

    def exclusive(self) -> contextlib.AbstractContextManager[None]:
        """Hold this while reading a store file, changing it and writing it back.

        It keeps two programs on this machine from losing each other's change to the store
        of that machine.

        Never call kitty while holding it. kitty's own thread takes the lock of this machine's
        store when a window closes, so a program that holds it and waits for kitty may wait
        for a kitty that waits for the lock.
        """

    def zmx_argv(self, *args: str) -> list[str]:
        """The command line that runs `zmx <args>` on this machine and ends, for a caller
        that captures what it prints. A window uses attach_command."""

    def check_zmx(self) -> None:
        """Make sure zmx can be run on this machine. HostError if it cannot."""

    def attach_command(self, win_id: str, cwd: str | None) -> tuple[list[str], str | None]:
        """What a kitty window runs to attach to zmx session `win_id` on this machine.

        Returns the command line, and the directory kitty should start it in: None when the
        command goes to `cwd` by itself, because the directory is on another machine.
        """


class Local:
    """The machine kitty runs on.

    KITTY_CONTEXTS_DIR overrides the store directory (the tests and the self-test harness
    use it). It is read on every call, so a test can change it after import.

    Files are read and written with Python's default text encoding, as they were before this
    layer existed.
    """

    address = None

    def _dir(self) -> Path:
        chosen = os.environ.get("KITTY_CONTEXTS_DIR")
        store = Path(chosen or DEFAULT_STORE_DIR).expanduser()
        if not chosen and not store.exists() and Path(OLD_STORE_DIR).expanduser().is_dir():
            done = subprocess.run([LOCAL_SH, "-c", _IMPORT_SCRIPT], stdin=subprocess.DEVNULL, capture_output=True, text=True)
            if done.returncode != 0:
                raise HostError(f"the contexts in {OLD_STORE_DIR} could not be copied to {store}: {done.stderr.strip()}")
        return store

    def names(self, pattern: str) -> list[str]:
        """File names in the store directory that match a glob pattern, sorted."""
        d = self._dir()
        if not d.is_dir():
            return []
        # Path.glob skips a directory it cannot read, so an unreadable store lists as empty too.
        return sorted(p.name for p in d.glob(pattern))

    def read(self, name: str) -> str:
        with (self._dir() / name).open(encoding="utf-8") as f:
            return f.read()

    def read_many(self, pattern: str) -> list[tuple[str, ReadResult]]:
        found: list[tuple[str, ReadResult]] = []
        for name in self.names(pattern):
            try:
                found.append((name, self.read(name)))
            except (OSError, ValueError) as e:
                found.append((name, e))
        return found

    def write(self, name: str, text: str) -> None:
        path = self._dir() / name
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(text)
            os.replace(tmp, path)  # atomic: a crash never leaves a half-written file
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def delete(self, name: str) -> bool:
        path = self._dir() / name
        if not path.exists():
            return False
        path.unlink()
        return True

    def _lock_path(self) -> Path:
        digest = hashlib.sha256(str(self._dir().resolve()).encode("utf-8")).hexdigest()[:16]
        return Path(tempfile.gettempdir()) / f"kitty-contexts-local-{digest}.lock"

    @contextlib.contextmanager
    def exclusive(self) -> Iterator[None]:
        """Serialize read-modify-write updates across local processes (kitty UI thread, picker, restore).

        HostError if the lock is not free within LOCAL_LOCK_TIMEOUT: kitty's own thread waits
        here too, and every window is frozen meanwhile. Holders only read and write one small
        file, so a longer wait means that one of them hangs or was stopped.
        """
        lock = self._lock_path()
        with open(lock, "a", encoding="utf-8") as held:
            deadline = time.monotonic() + LOCAL_LOCK_TIMEOUT
            while True:
                try:
                    fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise HostError(
                            f"the context store is in use by another program (its lock is {lock})"
                        ) from None
                    time.sleep(LOCAL_LOCK_POLL)
            yield

    def zmx_argv(self, *args: str) -> list[str]:
        """The zmx that config.json names for this machine; without one, the zmx on PATH.

        HostError if there is none, so that the message can say what to do about it.
        """
        configured = configured_zmx(socket.gethostname())
        if configured is None:
            zmx = shutil.which("zmx")
            if zmx is None:
                raise HostError(f"zmx is not on PATH. Name it in {CONFIG_FILE} (DESIGN.md, Settings).")
        else:
            path = os.path.expanduser(configured)
            # A relative path is refused: it would be looked up from wherever kitty was started.
            zmx = shutil.which(path) if os.path.isabs(path) or os.sep not in path else None
            if zmx is None:
                raise HostError(
                    f"{CONFIG_FILE} names {configured} as zmx for this machine, and that is not a program."
                    " Give its full path, or one that starts with ~."
                )
        return [zmx, *args]

    def check_zmx(self) -> None:
        """Make sure zmx can be run on this machine. HostError if it cannot."""
        self.zmx_argv()

    def attach_command(self, win_id: str, cwd: str | None) -> tuple[list[str], str | None]:
        return self.zmx_argv("attach", win_id, *session_command(win_id)), cwd


LOCAL: Host = Local()


# ---- another machine, over ssh ------------------------------------------------------------------

CONTROL_PERSIST = "10m"  # how long an idle shared connection stays open before the next login
SSH_TIMEOUT = 15.0  # seconds, for one command over the shared connection
ANSWER_TIMEOUT = 5.0  # seconds, for the picker's question whether the machine still answers
# When the user's ssh config sets no keepalive for a host, the shared connection gets this one:
# it asks the host for a sign of life every KEEPALIVE_SECONDS and ends itself when
# KEEPALIVE_MISSES in a row go unanswered (two minutes). Without one, a connection whose
# network has gone (a laptop that slept, a VPN that dropped) looks open for ever, and every
# window on it is frozen.
KEEPALIVE_SECONDS = 30
KEEPALIVE_MISSES = 4
WINDOW_POLL_SECONDS = 2  # how often a window whose connection is lost looks for a new one
WINDOW_AT_ONCE_SECONDS = 5  # an ssh that fails sooner than this, on an open connection, is not retried unasked
# Checked with fullmatch: `$` would also accept a trailing newline.
_ADDRESS = re.compile(r"[A-Za-z0-9_\[][A-Za-z0-9_.@:\[\]/-]*")  # what follows `ssh`; never an option
_PATTERN = re.compile(r"[A-Za-z0-9_.*?-]+")  # a file name or glob: nothing a shell could run
_NAME = re.compile(r"[A-Za-z0-9_.-]+")
# Text that can stand between double quotes in a script for the remote sh, and that script
# between single quotes for the remote login shell, and still mean itself.
_PLAIN = re.compile(r"[^'\"$`\\\x00-\x1f\x7f]+")
# What stops a command from logging in by itself: use the shared connection, never ask a
# question, and have no way to reach the network when there is no shared connection (this
# overrides a proxy from the user's ssh config).
_REUSE = ("-o", "ControlMaster=no", "-o", "BatchMode=yes", "-o", "ProxyCommand=false")

# Contexts were called workspaces until 2026-12, and their files were in another directory with
# another prefix. The first use of the new store on a machine copies them over; the old
# directory is left as it was. The copy is made beside the new directory and moved into place
# whole, so a copy that is cut short starts over the next time. zmx sessions are not affected:
# they are named after windows. LC_ALL: a damaged file may hold bytes that are not text.
# Runs under sh, on this machine and (in the scripts below) on another: see there for what it
# may not contain.
_IMPORT_SCRIPT = """\
old="$HOME/.local/share/kitty-workspaces"
new="$HOME/.local/share/kitty-contexts"
if [ -z "$KITTY_CONTEXTS_DIR" ] && [ -d "$old" ] && [ ! -e "$new" ]; then
  t="$new.$$.tmp"
  mkdir "$t" || exit 1
  for f in "$old"/ws-*.json "$old"/_open.json "$old"/hosts.json; do
    [ -e "$f" ] || continue
    n=${f##*/}
    case "$n" in
      ws-*) i=${n#ws-}; i=${i%.json}; n="ctx-$i.json"; e="/.id.: *.ws-$i/s/ws-$i/ctx-$i/" ;;
      _open.json) e="s/ws-/ctx-/g" ;;
      *) e="" ;;
    esac
    LC_ALL=C sed -e "$e" "$f" > "$t/$n" || cp "$f" "$t/$n" || { rm -rf "$t"; exit 1; }
  done
  if [ -e "$new" ]; then rm -rf "$t"; else mv "$t" "$new" || exit 1; fi
fi
"""

# Runs on the remote machine under its `sh`. It prints every matching store file between
# marker lines built from a random token (B), so file contents cannot be mistaken for a marker.
# The store directory is the one Local uses, on that machine.
# No single quotes and no doubled backslashes: the script is sent inside single quotes, and
# the remote login shell (sh, bash, zsh or fish) has to pass it to `sh` unchanged.
_READ_SCRIPT = _IMPORT_SCRIPT.replace("{", "{{").replace("}", "}}") + """\
B={token}
d=${{KITTY_CONTEXTS_DIR:-{store}}}
cd "$d" 2>/dev/null || {{ printf "%s END\\n" "$B"; exit 0; }}
for f in {pattern}; do
  [ -e "./$f" ] || continue
  printf "%s FILE %s\\n%s BODY\\n" "$B" "$f" "$B"
  if cat "./$f" 2>/dev/null; then s=ok; else s=unreadable; fi
  printf "\\n%s %s\\n" "$B" "$s"
done
printf "%s END\\n" "$B"
"""


# Replaces one store file with the text on stdin. The text goes to a temporary file first and
# is counted, so a connection that drops half way leaves the old file as it was.
_WRITE_SCRIPT = _IMPORT_SCRIPT.replace("{", "{{").replace("}", "}}") + """\
d=${{KITTY_CONTEXTS_DIR:-{store}}}
mkdir -p "$d" && cd "$d" || exit 1
t=./.{name}.$$.tmp
cat > "$t" || {{ rm -f "$t"; exit 1; }}
if [ $(( $(wc -c < "$t") )) -ne {size} ]; then
  rm -f "$t"
  echo "the file did not arrive whole" >&2
  exit 1
fi
mv "$t" ./{name}
"""

# Removes one store file, and says in its last line whether it was there.
_DELETE_SCRIPT = _IMPORT_SCRIPT.replace("{", "{{").replace("}", "}}") + """\
d=${{KITTY_CONTEXTS_DIR:-{store}}}
if [ -e "$d/{name}" ]; then
  rm "$d/{name}" && echo file-removed
else
  echo file-absent
fi
"""

# What a window of a remote context runs, under this machine's sh. "$@" is the ssh command
# that attaches to the window's session. ssh ends with 255 when it is the connection that
# failed, and with 0 when the shell there is left or the session is killed. After a 255 the
# window stays: it says so, waits until the shared connection is open again, and attaches
# again. The session was running on the host all along.
# - First the terminal is put back to plain keys, off the alternate screen and without mouse
#   reports. A program in the session may have changed those and never got to change them
#   back, and ctrl+c would then not reach this script.
# - If the connection is open and ssh failed at once, the reason is on the screen (the host
#   allows no more sessions, say), and the window waits for Enter before it tries again.
#   If ssh had run for a while, the connection was lost and is back already.
# - Keys typed while the window waited are dropped (stty, dd): they were not meant for the
#   shell on the host, and would otherwise be typed into it on attaching. dd only runs once
#   the terminal hands over what it has without waiting for a line.
# {check} asks this machine's ssh only; nothing goes over the network, and nothing logs in.
_WINDOW_SCRIPT = """\
while :; do
  started=$(date +%s)
  "$@"
  status=$?
  [ "$status" -eq 255 ] || exit "$status"
  printf "\\033[?1049l\\033[=0u\\033[?1000;1002;1003;1006;1004;2004l\\033[?25h\\033[0m"
  stty sane 2> /dev/null
  if {check}; then
    if [ $(( $(date +%s) - started )) -lt {at_once} ]; then
      printf "%s" {ended}
      read -r answer || exit 255
    fi
  else
    printf "%s\\n" {lost}
    until {check}; do sleep {poll}; done
  fi
  if saved=$(stty -g 2> /dev/null); then
    stty -icanon min 0 time 0 && dd bs=65536 count=1 > /dev/null 2>&1
    stty "$saved"
  fi
done
"""

# Says in its last line whether zmx can be run there: a path must be a program, a bare name
# must resolve to an executable file on PATH (not a shell builtin or keyword, which `command -v`
# accepts even though `exec "$z"` cannot run it).
_ZMX_CHECK_SCRIPT = """\
z={zmx}
case "$z" in
  */*) [ -f "$z" ] && [ -x "$z" ] ;;
  *)
    found=1
    if [ -n "$PATH" ]; then
      p="$PATH:"
      while [ -n "$p" ]; do
        d=${{p%%:*}}
        p=${{p#*:}}
        [ -n "$d" ] || d=.
        if [ -f "$d/$z" ] && [ -x "$d/$z" ]; then
          found=0
          break
        fi
      done
    fi
    [ "$found" -eq 0 ]
    ;;
esac && echo zmx-found || echo zmx-missing
"""


def ssh_bin() -> str:
    return shutil.which("ssh") or SSH_FALLBACK


_DOT_NAMES = frozenset({".", ".."})


def _valid_name(name: str) -> bool:
    """Whether `name` is a bare store file name: shell-safe and not `.` or `..`."""
    return bool(_NAME.fullmatch(name)) and name not in _DOT_NAMES


def _valid_pattern(pattern: str) -> bool:
    """Whether `pattern` is a bare store file glob: shell-safe and not `.` or `..`."""
    return bool(_PATTERN.fullmatch(pattern)) and pattern not in _DOT_NAMES


def _parse_read_reply(data: bytes, token: str) -> list[tuple[str, ReadResult]]:
    """Turn the output of _READ_SCRIPT into (name, text or error) pairs. HostError if it is cut short."""
    mark = token.encode()
    end = mark + b" END\n"
    if not data.endswith(end):
        raise HostError("the reply was cut short")
    found: list[tuple[str, ReadResult]] = []
    # Whatever the remote login shell printed before the first marker (a banner) is ignored.
    body_mark = b"\n" + mark + b" BODY\n"
    for chunk in data[: -len(end)].split(mark + b" FILE ")[1:]:
        content, sep, status = chunk.rpartition(b"\n" + mark + b" ")
        if not sep or status.strip() not in (b"ok", b"unreadable"):
            raise HostError("the reply was not in the expected form")
        header, has_body, body = content.partition(body_mark)
        if has_body:
            content = body
        else:
            header, has_nl, content = content.partition(b"\n")
            if not has_nl:
                raise HostError("the reply was not in the expected form")
        name = header.decode("utf-8", "replace")
        if not _valid_name(name):
            # Never show an odd name as it is: it ends up on the user's screen.
            found.append((re.sub(r"[^A-Za-z0-9_.-]", "?", name), ValueError("unexpected file name")))
        elif status.strip() == b"unreadable":
            found.append((name, OSError("the file cannot be read")))
        else:
            try:
                found.append((name, content.decode("utf-8")))
            except UnicodeDecodeError as e:
                found.append((name, e))
    return sorted(found, key=lambda pair: pair[0])


def _run_as_terminal_job(argv: list[str]) -> None:
    """Run a command the way an interactive shell runs a foreground job: in a process group
    of its own, which holds the terminal while the command runs.

    The shared connection has to outlive the terminal it was opened from. ssh's background
    process does, but a proxy command from the user's ssh config stays in the process group
    ssh was started in. When a terminal closes, the system hangs up the group that holds the
    terminal, and the connection would go with it. After this function that group is ours
    again, and what ssh left behind is in a group the system leaves alone.

    A job like that can be stopped with ctrl+z, and a tab without a shell has nobody to
    resume it. So the terminal's suspend key is off while the command runs. Afterwards the
    terminal's settings are put back and whatever was typed meanwhile is dropped.

    Without a terminal, or when this process does not hold it, the command just runs.
    OSError if the command cannot be started.
    """
    try:
        tty = os.open("/dev/tty", os.O_RDWR | os.O_NOCTTY)
    except OSError:
        subprocess.run(argv)
        return
    try:
        ours = os.getpgrp()
        if os.tcgetpgrp(tty) != ours:
            subprocess.run(argv)
            return

        def give(group: int) -> None:
            # A group that does not hold the terminal is stopped (SIGTTOU) when it sets the
            # terminal's group, unless it ignores that signal for the moment.
            previous = signal.signal(signal.SIGTTOU, signal.SIG_IGN)
            try:
                os.tcsetpgrp(tty, group)
            finally:
                signal.signal(signal.SIGTTOU, signal.SIG_DFL if previous is None else previous)

        def take_terminal() -> None:  # runs in the new process, before it becomes the command
            os.setpgid(0, 0)
            give(os.getpgrp())

        settings = termios.tcgetattr(tty)
        no_suspend = termios.tcgetattr(tty)
        for key in ("VSUSP", "VDSUSP"):  # ctrl+z, and on macOS ctrl+y
            if hasattr(termios, key):
                no_suspend[6][getattr(termios, key)] = bytes([os.fpathconf(tty, "PC_VDISABLE")])
        termios.tcsetattr(tty, termios.TCSANOW, no_suspend)
        try:
            subprocess.run(argv, preexec_fn=take_terminal)
        finally:
            give(ours)  # also when the command could not be started: its process had the terminal by then
            # Only now, holding the terminal again: a group that does not hold it may not change it.
            termios.tcsetattr(tty, termios.TCSAFLUSH, settings)
    finally:
        os.close(tty)


class Ssh:
    """Another machine, reached over ssh.

    `address` is what the user would type after `ssh`: a host name, `user@host`, or an alias
    from their ssh config.

    Everything goes through ONE shared connection per address (OpenSSH connection sharing).
    connect() opens it, and that is the only command that logs in; it must run in a terminal,
    because the login may ask for a password or a security-key touch. Every other command
    reuses that connection and is built so that it cannot open one of its own: when there is
    no shared connection it fails at once with HostError. So nothing here can make the user's
    security key ask for a touch behind their back, or hang waiting for one.
    """

    def __init__(self, address: str, timeout: float = SSH_TIMEOUT) -> None:
        """`timeout`: how many seconds one command may take before it counts as unanswered."""
        if not isinstance(address, str) or not _ADDRESS.fullmatch(address):
            raise ValueError(f"not an ssh address: {address!r}")
        self.address = address
        self._timeout = timeout

    def _control_path(self) -> str:
        """The socket of the shared connection. Derived from the address by us, not by ssh's
        own %C, which changes with proxy options and so could differ between two commands."""
        return str(Path("~/.ssh").expanduser() / f"kctx-{hashlib.sha256(self.address.encode()).hexdigest()[:16]}")

    def _control_path_option(self) -> str:
        """Format ControlPath for OpenSSH `-o`: escape `%` tokens and quote whitespace or quotes."""
        value = self._control_path().replace("%", "%%")
        if any(ch.isspace() or ch in "\"'\\" for ch in value):
            value = '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'
        return f"ControlPath={value}"

    def _ssh(self, *options: str) -> list[str]:
        return [ssh_bin(), "-o", self._control_path_option(), *options, "--", self.address]

    def connect(self) -> bool:
        """Open the shared connection: the login. True if the connection is open afterwards.

        ssh talks to the user on this process's terminal, so call it only where they can
        answer. ssh leaves the connection running in the background and returns.
        HostError if the login cannot be started: no ssh program, or no directory for the
        connection's socket.
        """
        argv = [*self._ssh("-o", "ControlMaster=auto", "-o", f"ControlPersist={CONTROL_PERSIST}", *self._keepalive()), "true"]
        try:
            Path(self._control_path()).parent.mkdir(mode=0o700, exist_ok=True)  # ssh does not create it
            _run_as_terminal_job(argv)
        except OSError as e:
            raise HostError(f"{self.address}: the login could not be started: {e}") from e
        return self.connected()

    def _keepalive(self) -> tuple[str, ...]:
        """The login's options for a keepalive; none when the user's ssh config sets one for this host.

        `ssh -G` prints the settings ssh would use, without connecting. (A `Match exec` line in
        the ssh config runs its command for it, as for every ssh command.) If it cannot be asked,
        the keepalive is added: a connection that is given up a little early is the smaller harm.
        """
        try:
            done = subprocess.run(
                [ssh_bin(), "-G", "--", self.address], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5
            )
            settings = dict(line.split(None, 1) for line in done.stdout.splitlines() if len(line.split(None, 1)) == 2)
            if done.returncode == 0 and settings.get("serveraliveinterval", "0").strip() != "0":
                return ()
        except (OSError, subprocess.TimeoutExpired):
            pass
        return ("-o", f"ServerAliveInterval={KEEPALIVE_SECONDS}", "-o", f"ServerAliveCountMax={KEEPALIVE_MISSES}")

    def connected(self) -> bool:
        """Whether the shared connection is open. Asks the local ssh only; nothing goes over the network."""
        try:
            done = subprocess.run(self._ssh("-O", "check"), stdin=subprocess.DEVNULL, capture_output=True, timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            return False
        return done.returncode == 0

    def disconnect(self) -> None:
        """Close the shared connection, if there is one."""
        try:
            subprocess.run(self._ssh("-O", "exit"), stdin=subprocess.DEVNULL, capture_output=True, timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            pass

    def answers(self) -> bool:
        """Whether the machine answers on the shared connection: one short command, there and back.

        False only when it stays silent: the connection looks open and its network has gone.
        HostError for anything else, such as no connection at all.
        """
        try:
            self._run("true", timeout=ANSWER_TIMEOUT)
        except NoAnswer:
            return False
        return True

    def _run(self, script: str, data: bytes | None = None, timeout: float | None = None) -> bytes:
        """Run a shell script on the machine through the shared connection; return what it prints.

        `data` is what the script reads on its standard input; without it there is nothing to read.
        NoAnswer if the machine has not answered after `timeout` seconds (without one, this
        host's own).
        """
        timeout = self._timeout if timeout is None else timeout
        # One word, quoted for the remote login shell, which hands the script to sh.
        argv = [*self._ssh(*_REUSE), "sh -c " + shlex.quote(script)]
        feed = {"stdin": subprocess.DEVNULL} if data is None else {"input": data}
        try:
            done = subprocess.run(argv, capture_output=True, timeout=timeout, **feed)
        except subprocess.TimeoutExpired as e:
            raise NoAnswer(
                f"{self.address}: no answer after {timeout:.0f} seconds. If its connection has gone,"
                " connect again from the picker's Remote hosts."
            ) from e
        except OSError as e:
            raise HostError(f"{self.address}: cannot run ssh: {e}") from e
        if done.returncode != 0:
            if not self.connected():
                raise HostError(f"{self.address}: not connected")
            reason = done.stderr.decode("utf-8", "replace").strip().splitlines()
            if any("Session open refused by peer" in line for line in reason):
                # Every window and every command is one session on the shared connection.
                raise HostError(f"{self.address}: the host allows no more sessions on one connection (MaxSessions in its sshd_config)")
            raise HostError(f"{self.address}: {reason[-1] if reason else f'ssh exited with status {done.returncode}'}")
        return done.stdout

    def read_many(self, pattern: str) -> list[tuple[str, ReadResult]]:
        if not _valid_pattern(pattern):
            raise ValueError(f"not a file pattern: {pattern!r}")
        token = secrets.token_hex(16)
        store = DEFAULT_STORE_DIR.replace("~", "$HOME", 1)
        reply = self._run(_READ_SCRIPT.format(token=token, store=store, pattern=pattern))
        try:
            return _parse_read_reply(reply, token)
        except HostError as e:
            raise HostError(f"{self.address}: {e}") from e

    def read(self, name: str) -> str:
        if not _valid_name(name):
            raise ValueError(f"not a file name: {name!r}")
        found = dict(self.read_many(name))
        if name not in found:
            raise FileNotFoundError(name)
        if isinstance(found[name], Exception):
            raise found[name]
        return found[name]

    def write(self, name: str, text: str) -> None:
        if not _valid_name(name):
            raise ValueError(f"not a file name: {name!r}")
        data = text.encode("utf-8")
        store = DEFAULT_STORE_DIR.replace("~", "$HOME", 1)
        self._run(_WRITE_SCRIPT.format(store=store, name=name, size=len(data)), data)

    @contextlib.contextmanager
    def exclusive(self) -> Iterator[None]:
        """Actions for another machine run in background processes, several at a time: two
        new tabs in a row, or many windows closing at once. Each reads the context's file
        and writes it back, and without this the last one to write would undo the others.

        The lock is a file on this machine, beside the connection's socket. It orders the
        programs of this machine. It does not see a kitty on a third machine.
        """
        lock = self._control_path() + ".lock"
        os.makedirs(os.path.dirname(lock), mode=0o700, exist_ok=True)
        with open(lock, "w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)  # waits; released when the file is closed
            yield

    def delete(self, name: str) -> bool:
        if not _valid_name(name):
            raise ValueError(f"not a file name: {name!r}")
        store = DEFAULT_STORE_DIR.replace("~", "$HOME", 1)
        reply = self._run(_DELETE_SCRIPT.format(store=store, name=name)).decode("utf-8", "replace")
        answer = reply.splitlines()[-1:]  # the last line: the login shell may print something of its own first
        if answer not in (["file-removed"], ["file-absent"]):
            raise HostError(f"{self.address}: the reply was not in the expected form")
        return answer == ["file-removed"]

    def zmx_argv(self, *args: str) -> list[str]:
        for arg in args:
            if not _NAME.fullmatch(arg):
                raise ValueError(f"not a zmx argument: {arg!r}")
        script = f'z={self._zmx_word()}; exec "$z" ' + " ".join(args)
        # -n: it has nothing to read. No -t: its output is captured, it is not a terminal.
        return [*self._ssh("-n", *_REUSE), "sh -c " + shlex.quote(script)]

    @property
    def machine(self) -> str:
        """The host part of the address: the name config.json lists this machine's zmx under."""
        return self.address.rpartition("@")[2]

    def _zmx_word(self) -> str:
        """The zmx program on that machine, as a word for its sh.

        What config.json names for the machine; without that, `zmx` on the PATH a command
        gets there, which is shorter than the PATH of a terminal: no shell start-up file for
        terminals is read.
        """
        zmx = configured_zmx(self.machine) or "zmx"
        relative = "/" in zmx and not zmx.startswith(("/", "~/"))
        if relative or zmx.startswith("-") or not _PLAIN.fullmatch(zmx):  # "-x" would be read as an option
            raise HostError(
                f"{CONFIG_FILE} names {zmx} as zmx for {self.machine}. Give its full path there, or one that starts with ~/."
            )
        return f'"$HOME{zmx[1:]}"' if zmx.startswith("~/") else f'"{zmx}"'

    def check_zmx(self) -> None:
        """Make sure zmx can be run on that machine. HostError saying where to name it if not.

        For before a window is opened: a window whose zmx is missing closes the moment it
        opens, with nothing left to read.
        """
        reply = self._run(_ZMX_CHECK_SCRIPT.format(zmx=self._zmx_word())).decode("utf-8", "replace")
        answer = reply.splitlines()[-1:]  # the last line: the login shell may print something of its own first
        if answer == ["zmx-found"]:
            return
        if answer != ["zmx-missing"]:
            raise HostError(f"{self.address}: the reply was not in the expected form")
        named = configured_zmx(self.machine)
        problem = f"{named} is not a program there" if named else "zmx is not on the PATH that a command gets there"
        raise HostError(
            f'{self.address}: {problem}. Name it in {CONFIG_FILE} under zmxPath, hosts, "{self.machine}" (DESIGN.md, Settings).'
        )

    def _attach_argv(self, win_id: str, cwd: str | None) -> list[str]:
        """The ssh command that attaches a terminal to the zmx session `win_id` on that machine."""
        if not _NAME.fullmatch(win_id) or win_id.startswith("-"):
            raise ValueError(f"not a session name: {win_id!r}")
        # Only a full path is used, and only one the remote shells cannot misread. Otherwise
        # the session starts in the home directory, as it does when the directory is gone.
        usable = cwd and cwd.startswith("/") and _PLAIN.fullmatch(cwd)
        go = f'cd "{cwd}" 2> /dev/null; ' if usable else ""
        script = f'{go}z={self._zmx_word()}; exec "$z" attach {win_id} {shlex.join(session_command(win_id))}'
        # -t: the kitty window is a terminal, so the session gets one on that machine too.
        return [*self._ssh("-t", *_REUSE), "sh -c " + shlex.quote(script)]

    def attach_command(self, win_id: str, cwd: str | None) -> tuple[list[str], str | None]:
        """What a kitty window runs: the attach, and what to do when its connection is lost (_WINDOW_SCRIPT)."""
        attach = self._attach_argv(win_id, cwd)
        # The socket is looked for first: a window that waits then starts no program to find out.
        check = f"[ -e {shlex.quote(self._control_path())} ] && {shlex.join(self._ssh('-O', 'check'))} > /dev/null 2>&1"
        lost = (
            f"\n[contexts] The connection to {self.address} is gone. The session keeps running on that machine.\n"
            "Connect again from the picker's Remote hosts, and this window attaches to it again.\n"
            "ctrl+c closes this window."
        )
        ended = (
            f"\n[contexts] ssh ended at once with an error, though the connection to {self.address} is open.\n"
            "If it said why, that is above. "
            "Enter tries again. ctrl+c closes this window. "
        )
        window = _WINDOW_SCRIPT.format(
            check=check, poll=WINDOW_POLL_SECONDS, at_once=WINDOW_AT_ONCE_SECONDS, lost=shlex.quote(lost), ended=shlex.quote(ended)
        )
        return [LOCAL_SH, "-c", window, "sh", *attach], None


# ---- the remote hosts the user has added ----------------------------------------------------------

HOSTS_FILE = "hosts.json"  # in this machine's store directory; not matched by the ctx-*.json scan
_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,31}")


def saved() -> dict[str, str]:
    """The remote hosts the user has added: label -> ssh address.

    ValueError naming the file if it cannot be read or is damaged. It is not treated as
    empty: the next add would then overwrite the user's list.
    """
    try:
        data = json.loads(LOCAL.read(HOSTS_FILE))
        version = data.get("version", 1)
        if type(version) is not int or version != 1:
            raise ValueError(f"unsupported version {version!r}")
        entries = data["hosts"]
        for label, address in entries.items():
            if not isinstance(label, str) or not _LABEL.fullmatch(label):
                raise ValueError(f"bad host name {label!r}")
            Ssh(address)  # raises for anything that is not an ssh address
        return dict(entries)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        raise ValueError(f"{HOSTS_FILE}: {type(e).__name__}: {e}") from e


def _save(entries: dict[str, str]) -> None:
    LOCAL.write(HOSTS_FILE, json.dumps({"version": 1, "hosts": entries}, indent=2) + "\n")


def add(label: str, address: str) -> None:
    """Remember a remote host under a short name, replacing an entry with the same name."""
    if not isinstance(label, str) or not _LABEL.fullmatch(label):
        raise ValueError(f"not a host name: {label!r} (use letters, digits, - _ . and at most 32 characters)")
    Ssh(address)
    entries = saved()
    entries[label] = address
    _save(entries)


def remove(label: str) -> bool:
    """Forget a remote host. False if there was none by that name. The machine is not touched."""
    entries = saved()
    if label not in entries:
        return False
    del entries[label]
    _save(entries)
    return True
