"""The store: one JSON file per workspace. Pure Python, no kitty imports. See DESIGN.md.

The files live on the machine that runs the workspace's zmx sessions. Every function takes
that machine as `host` and reaches the files only through it (hosts.py); this module decides
what the files mean. `host` defaults to the machine kitty runs on.
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict

from .hosts import LOCAL, Host, HostError, ReadResult
from .models import SCHEMA_VERSION, STATE_DETACHED, STATE_OPEN, Tab, Window, Workspace

# Checked with fullmatch: `$` would also accept a trailing newline.
_ID = re.compile(r"(ws|tab|win)-[0-9a-f]{8}")
_STATES = (STATE_OPEN, STATE_DETACHED)
_PLACEMENTS = ("vsplit", "hsplit")


def validate_id(value: str) -> str:
    # Workspace IDs become filenames and window IDs become zmx session names.
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise ValueError(f"invalid id {value!r}")
    return value


class StoreError(ValueError):
    """A store file that cannot be read as a workspace. The message starts with the file's name."""


def _file_name(ws_id: str) -> str:
    return f"{validate_id(ws_id)}.json"


def _dict(value: object, what: str) -> dict:
    if not isinstance(value, dict):
        raise ValueError(f"{what} is not an object")
    return value


def _list(value: object, what: str) -> list:
    if not isinstance(value, list):
        raise ValueError(f"{what} is not a list")
    return value


def _from_dict(d: dict) -> Workspace:
    d = _dict(d, "workspace")
    version = d.get("version", SCHEMA_VERSION)
    if type(version) is not int or version != SCHEMA_VERSION:
        raise ValueError(f"unsupported workspace schema version {version!r}")
    tabs = []
    for raw_tab in _list(d.get("tabs", []), "tabs"):
        t = _dict(raw_tab, "tab")
        windows = []
        for raw_win in _list(t.get("windows", []), "windows"):
            w = _dict(raw_win, "window")
            windows.append(
                Window(
                    id=w["id"],
                    label=w["label"],
                    cwd=w.get("cwd"),
                    state=w.get("state", STATE_DETACHED),
                    placement=w.get("placement"),
                )
            )
        tabs.append(Tab(id=t["id"], label=t["label"], windows=windows))
    return Workspace(
        id=d["id"],
        label=d["label"],
        version=version,
        tabs=tabs,
    )


def _check(ws: Workspace, name: str) -> None:
    """Reject what a hand-edited file can hold and the rest of the code cannot work with."""
    if _file_name(ws.id) != name:
        raise ValueError(f"id {ws.id!r} does not match the file name")
    windows = [w for tab in ws.tabs for w in tab.windows]
    for item in [ws, *ws.tabs, *windows]:
        if not isinstance(item.label, str):
            raise ValueError(f"label {item.label!r} is not text")
    for item in [*ws.tabs, *windows]:
        validate_id(item.id)  # window ids become zmx session names
    for win in windows:
        if win.cwd is not None and not isinstance(win.cwd, str):
            raise ValueError(f"cwd {win.cwd!r} is not a path")
        if not isinstance(win.state, str) or win.state not in _STATES:
            raise ValueError(f"state {win.state!r} is not valid")
        if win.placement is not None and (
            not isinstance(win.placement, str) or win.placement not in _PLACEMENTS
        ):
            raise ValueError(f"placement {win.placement!r} is not valid")


def _parse(name: str, result: ReadResult) -> Workspace:
    """The workspace in one store file, given what reading that file gave: its text or an error.

    StoreError if the file is damaged. FileNotFoundError if it is gone and HostError if its
    machine cannot be used: neither says anything about the file, so they pass through.
    """
    try:
        if isinstance(result, Exception):
            raise result
        ws = _from_dict(json.loads(result))
        _check(ws, name)
        return ws
    except (FileNotFoundError, HostError):
        raise
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        # Truncated or hand-edited JSON, another schema version, a missing or wrong-typed
        # field, an id that is not one, no permission.
        raise StoreError(f"{name}: {type(e).__name__}: {e}") from e


def _read(name: str, host: Host) -> Workspace:
    """Read and parse one workspace file. Raises what _parse raises."""
    try:
        result: ReadResult = host.read(name)
    except (OSError, ValueError) as e:
        result = e
    return _parse(name, result)


def load(ws_id: str, host: Host = LOCAL) -> Workspace | None:
    """The stored workspace, or None if there is none.

    StoreError if its file is damaged, HostError if the host cannot be used.
    """
    try:
        return _read(_file_name(ws_id), host)
    except FileNotFoundError:
        return None


def scan(host: Host = LOCAL) -> tuple[list[Workspace], list[str]]:
    """Every readable workspace, sorted by label, and one message per file that could not be read.

    A damaged file is skipped, not fatal: one bad file must not hide the other workspaces.
    Each message starts with the file's name, so the user can find it and fix or delete it.
    HostError if the host cannot be used: that is not an empty store.

    The host is asked once for all the files, because a question to another machine is slow.
    """
    workspaces, problems = [], []
    for name, result in host.read_many("ws-*.json"):
        try:
            workspaces.append(_parse(name, result))
        except FileNotFoundError:
            continue  # deleted while we were listing
        except StoreError as e:
            problems.append(str(e))
    return sorted(workspaces, key=lambda w: w.label.lower()), problems


def list_all(host: Host = LOCAL) -> list[Workspace]:
    """Every readable workspace, sorted by label. scan() also says which files were skipped."""
    return scan(host)[0]


def save(ws: Workspace, host: Host = LOCAL) -> None:
    """Write the workspace's file. OSError if the host cannot write it."""
    host.write(_file_name(ws.id), json.dumps(asdict(ws), indent=2) + "\n")


OPEN_FILE = "_open.json"  # not matched by scan(), which reads ws-*.json


def load_open_ids(host: Host = LOCAL) -> list[str]:
    """Workspaces that were open when last changed, in the order they were opened (for startup restore).

    A missing or damaged file counts as empty, and entries that are not ids are dropped. This
    list only feeds startup restore, so a bad copy must not stop a workspace from opening or
    being killed. The next workspace that is opened rewrites the file.

    HostError if the host cannot be used: the list is unknown then, not empty, and treating
    it as empty would have the next change overwrite it.
    """
    try:
        ids = json.loads(host.read(OPEN_FILE))
    except HostError:
        raise
    except (OSError, ValueError):
        return []
    if not isinstance(ids, list):
        return []
    return [x for x in ids if isinstance(x, str) and _ID.fullmatch(x)]


def _save_open_ids(ids: list[str], host: Host) -> None:
    host.write(OPEN_FILE, json.dumps(ids, indent=2) + "\n")


def add_open_id(ws_id: str, host: Host = LOCAL) -> None:
    ids = load_open_ids(host)
    if ws_id not in ids:
        ids.append(validate_id(ws_id))
        _save_open_ids(ids, host)


def remove_open_id(ws_id: str, host: Host = LOCAL) -> None:
    ids = load_open_ids(host)
    if ws_id in ids:
        ids.remove(ws_id)
        _save_open_ids(ids, host)


def delete(ws_id: str, host: Host = LOCAL) -> bool:
    """Remove the workspace's file. False if there was none."""
    return host.delete(_file_name(ws_id))

