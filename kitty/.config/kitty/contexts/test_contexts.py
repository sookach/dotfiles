"""Run from the kitty config dir: python3 -m unittest contexts.test_contexts -v

No kitty needed: kitten @ calls are mocked where they occur.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from unittest import mock

import io
import pathlib
import runpy
import shlex
import subprocess
import sys
import time
import types

from contexts import actions, kitty_cmd as kc, kitty_remote as kr, ops, storage
from contexts.models import STATE_DETACHED, STATE_OPEN, Tab, Window, Context


class _StoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._env = mock.patch.dict(
            os.environ, {"KITTY_CONTEXTS_DIR": self._tmp.name}
        )
        self._env.start()

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()


class StorageTests(_StoreTest):
    def test_roundtrip(self) -> None:
        ctx = ops.new_context("api")
        ops.add_window(ctx, "editor", "/tmp")
        ops.add_window(ctx, "logs", None)
        storage.save(ctx)
        self.assertEqual(storage.load(ctx.id), ctx)

    def test_one_file_per_context(self) -> None:
        a, b = ops.new_context("a"), ops.new_context("b")
        storage.save(a)
        storage.save(b)
        self.assertEqual(
            sorted(os.listdir(self._tmp.name)), sorted([f"{a.id}.json", f"{b.id}.json"])
        )

    def test_list_is_sorted_by_label(self) -> None:
        storage.save(ops.new_context("zeta"))
        storage.save(ops.new_context("Alpha"))
        self.assertEqual([w.label for w in storage.list_all()], ["Alpha", "zeta"])

    def test_missing_dir_and_missing_file(self) -> None:
        self.assertEqual(storage.list_all(), [])
        self.assertIsNone(storage.load("ctx-00000000"))

    def test_rejects_bad_ids(self) -> None:
        for bad in ["../x", "ctx-zz", "api", "", "ctx-1234567", "win-12345678/../x"]:
            with self.subTest(id=bad), self.assertRaises(ValueError):
                storage.validate_id(bad)

    def test_rejects_unknown_schema_version(self) -> None:
        path = os.path.join(self._tmp.name, "ctx-00000001.json")
        with open(path, "w") as f:
            json.dump({"version": 99, "id": "ctx-00000001", "label": "x", "tabs": []}, f)
        with self.assertRaises(ValueError):
            storage.load("ctx-00000001")

    def _write(self, name: str, text: str) -> None:
        with open(os.path.join(self._tmp.name, name), "w") as f:
            f.write(text)

    def test_a_damaged_file_is_skipped_and_named_and_the_rest_still_list(self) -> None:
        good = ops.new_context("good")
        storage.save(good)
        self._write("ctx-00000001.json", "{ truncated")
        self._write("ctx-00000002.json", json.dumps({"version": 99, "id": "ctx-00000002", "label": "x", "tabs": []}))
        self._write("ctx-00000003.json", json.dumps({"version": 1, "label": "no id", "tabs": []}))
        self._write("ctx-00000004.json", json.dumps(["not", "a", "context"]))
        contexts, problems = storage.scan()
        self.assertEqual([w.label for w in contexts], ["good"])
        self.assertEqual([p.split(":")[0] for p in problems],
                         ["ctx-00000001.json", "ctx-00000002.json", "ctx-00000003.json", "ctx-00000004.json"])
        self.assertEqual([w.label for w in storage.list_all()], ["good"])

    def test_a_file_with_values_the_code_cannot_use_is_damaged_too(self) -> None:
        good = ops.new_context("good")
        storage.save(good)
        win = {"id": "win-00000001", "label": "w"}
        tab = {"id": "tab-00000001", "label": "t", "windows": [win]}
        cases = {
            "ctx-00000001": {"label": None},  # sorting by label would fail
            "ctx-00000002": {"id": "ctx-0000000f"},  # claims another file's id
            "ctx-00000003": {"tabs": [dict(tab, windows=[dict(win, id="../../x")])]},  # would become a zmx session name
            "ctx-00000004": {"tabs": [dict(tab, label=7)]},
            "ctx-00000005": {"tabs": [dict(tab, windows=[dict(win, cwd=7)])]},
            "ctx-00000006": {"tabs": "none"},
        }
        for name, change in cases.items():
            self._write(f"{name}.json", json.dumps({"version": 1, "id": name, "label": "x", "tabs": [tab], **change}))
        contexts, problems = storage.scan()
        self.assertEqual([w.label for w in contexts], ["good"])
        self.assertEqual([p.split(":")[0] for p in problems], [f"{name}.json" for name in cases])

    def test_loading_a_damaged_file_names_it(self) -> None:
        self._write("ctx-00000001.json", "{ truncated")
        with self.assertRaises(storage.StoreError) as cm:
            storage.load("ctx-00000001")
        self.assertTrue(str(cm.exception).startswith("ctx-00000001.json: "))

    def test_a_damaged_open_list_counts_as_empty_and_is_rewritten(self) -> None:
        for text in ("{ truncated", json.dumps({"not": "a list"})):
            with self.subTest(text=text):
                self._write(storage.OPEN_FILE, text)
                self.assertEqual(storage.load_open_ids(), [])
                storage.add_open_id("ctx-aaaaaaaa")
                self.assertEqual(storage.load_open_ids(), ["ctx-aaaaaaaa"])
        self._write(storage.OPEN_FILE, json.dumps(["ctx-aaaaaaaa", "../x", 7, "ctx-bbbbbbbb"]))
        self.assertEqual(storage.load_open_ids(), ["ctx-aaaaaaaa", "ctx-bbbbbbbb"])  # entries that are not ids are dropped

    def test_save_is_atomic_no_tmp_left(self) -> None:
        ctx = ops.new_context("ctx")
        storage.save(ctx)
        self.assertEqual(os.listdir(self._tmp.name), [f"{ctx.id}.json"])

    def test_delete(self) -> None:
        ctx = ops.new_context("ctx")
        storage.save(ctx)
        self.assertTrue(storage.delete(ctx.id))
        self.assertFalse(storage.delete(ctx.id))

    def test_rejects_ids_with_trailing_newline(self) -> None:
        for bad in ("ctx-00000001\n", "tab-00000001\n", "win-00000001\n"):
            with self.subTest(id=bad):
                with self.assertRaises(
                    ValueError,
                    msg="L-001: validate_id accepted trailing newline",
                ):
                    storage.validate_id(bad)

        good = ops.new_context("good")
        storage.save(good)
        win = {"id": "win-00000001", "label": "w"}
        tab = {"id": "tab-00000001", "label": "t", "windows": [win]}
        bad_files = {
            "ctx-00000001": {"tabs": [dict(tab, windows=[dict(win, id="win-00000001\n")])]},
            "ctx-00000002": {"tabs": [dict(tab, id="tab-00000001\n")]},
        }
        for name, change in bad_files.items():
            self._write(
                f"{name}.json",
                json.dumps({"version": 1, "id": name, "label": "x", "tabs": [tab], **change}),
            )

        contexts, problems = storage.scan()
        with self.subTest(check="scan_contexts"):
            self.assertEqual(
                [w.label for w in contexts],
                ["good"],
                "L-001: scan accepted context file with trailing newline id",
            )
        with self.subTest(check="scan_problems"):
            self.assertEqual(
                [p.split(":")[0] for p in problems],
                ["ctx-00000001.json", "ctx-00000002.json"],
                "L-001: scan did not report trailing newline id files",
            )
        for name in bad_files:
            with self.subTest(load=name):
                with self.assertRaises(
                    storage.StoreError,
                    msg="L-001: load accepted context file with trailing newline id",
                ):
                    storage.load(name)

        self._write(
            storage.OPEN_FILE,
            json.dumps(["ctx-aaaaaaaa", "ctx-00000001\n", "ctx-bbbbbbbb"]),
        )
        with self.subTest(check="load_open_ids"):
            self.assertEqual(
                storage.load_open_ids(),
                ["ctx-aaaaaaaa", "ctx-bbbbbbbb"],
                "L-001: load_open_ids retained id with trailing newline",
            )

    def test_rejects_wrong_typed_version_containers_placement_and_state(self) -> None:
        good = ops.new_context("good")
        storage.save(good)
        win = {"id": "win-00000001", "label": "w"}
        tab = {"id": "tab-00000001", "label": "t", "windows": [win]}
        cases = {
            "ctx-00000001": {"version": True},
            "ctx-00000002": {"tabs": {}},
            "ctx-00000003": {"tabs": ""},
            "ctx-00000004": {"tabs": [dict(tab, windows={})]},
            "ctx-00000005": {"tabs": [dict(tab, windows="")]},
            "ctx-00000006": {"tabs": [dict(tab, windows=[dict(win, placement=123)])]},
            "ctx-00000007": {"tabs": [dict(tab, windows=[dict(win, placement="bogus")])]},
            "ctx-00000008": {"tabs": [dict(tab, windows=[dict(win, state=123)])]},
            "ctx-00000009": {"tabs": [dict(tab, windows=[dict(win, state="bogus")])]},
        }
        for name, change in cases.items():
            self._write(
                f"{name}.json",
                json.dumps({"version": 1, "id": name, "label": "x", "tabs": [tab], **change}),
            )

        contexts, problems = storage.scan()
        with self.subTest(check="scan_contexts"):
            self.assertEqual(
                [w.label for w in contexts],
                ["good"],
                "L-002: scan accepted damaged context fields",
            )
        with self.subTest(check="scan_problems"):
            self.assertEqual(
                [p.split(":")[0] for p in problems],
                [f"{name}.json" for name in cases],
                "L-002: scan did not report damaged context fields",
            )
        for name in cases:
            with self.subTest(load=name):
                with self.assertRaises(
                    storage.StoreError,
                    msg="L-002: load accepted damaged context fields",
                ):
                    storage.load(name)


class OpsTests(unittest.TestCase):
    def test_new_ids_are_valid(self) -> None:
        ctx = ops.new_context("x")
        storage.validate_id(ctx.id)
        win = ops.add_window(ctx, "w", None)
        storage.validate_id(win.id)
        storage.validate_id(ctx.tabs[0].id)

    def test_add_window_starts_new_tab_then_joins_tab(self) -> None:
        ctx = ops.new_context("x")
        first = ops.add_window(ctx, "a", None)
        tab_id = ctx.tabs[0].id
        second = ops.add_window(ctx, "b", None, tab_id=tab_id)
        self.assertEqual(len(ctx.tabs), 1)
        self.assertEqual([w.id for w in ctx.tabs[0].windows], [first.id, second.id])
        ops.add_window(ctx, "c", None)
        self.assertEqual(len(ctx.tabs), 2)

    def test_new_windows_are_open(self) -> None:
        ctx = ops.new_context("x")
        self.assertEqual(ops.add_window(ctx, "a", None).state, STATE_OPEN)

    def test_set_state_and_find(self) -> None:
        ctx = ops.new_context("x")
        win = ops.add_window(ctx, "a", None)
        self.assertTrue(ops.set_state(ctx, win.id, STATE_DETACHED))
        self.assertEqual(ops.find_window(ctx, win.id)[1].state, STATE_DETACHED)
        self.assertFalse(ops.set_state(ctx, "win-00000000", STATE_OPEN))

    def test_tab_detached_only_when_all_windows_detached(self) -> None:
        tab = Tab(
            "tab-00000001",
            "t",
            [
                Window("win-00000001", "a", state=STATE_DETACHED),
                Window("win-00000002", "b", state=STATE_OPEN),
            ],
        )
        self.assertFalse(tab.detached)
        tab.windows[1].state = STATE_DETACHED
        self.assertTrue(tab.detached)

    def test_remove_window_drops_empty_tab(self) -> None:
        ctx = ops.new_context("x")
        a = ops.add_window(ctx, "a", None)
        b = ops.add_window(ctx, "b", None, tab_id=ctx.tabs[0].id)
        ops.add_window(ctx, "c", None)
        self.assertTrue(ops.remove_window(ctx, a.id))
        self.assertEqual(len(ctx.tabs), 2)
        self.assertTrue(ops.remove_window(ctx, b.id))
        self.assertEqual(len(ctx.tabs), 1)  # tab with only c remains
        self.assertFalse(ops.remove_window(ctx, b.id))

    def test_rename_keeps_id(self) -> None:
        ctx = ops.new_context("old")
        before = ctx.id
        ops.rename(ctx, "new")
        self.assertEqual((ctx.id, ctx.label), (before, "new"))


# A captured-shape `kitten @ ls`, trimmed to the keys we read.
LS = [
    {
        "id": 1,
        "is_focused": False,
        "tabs": [
            {
                "id": 10,
                "title": "other",
                "windows": [{"id": 99, "cwd": "/elsewhere", "user_vars": {}}],
            },
        ],
    },
    {
        "id": 2,
        "is_focused": True,
        "tabs": [
            {
                "id": 20,
                "title": "editor",
                "windows": [
                    {
                        "id": 5,
                        "cwd": "/src/app",
                        "user_vars": {
                            "kitty_context": "ctx-aaaaaaaa",
                            "kitty_window": "win-11111111",
                        },
                    },
                    {
                        "id": 7,
                        "cwd": "/src/app",
                        "user_vars": {
                            "kitty_context": "ctx-aaaaaaaa",
                            "kitty_window": "win-22222222",
                        },
                    },
                ],
            },
            {
                "id": 21,
                "title": "shell",
                "windows": [{"id": 8, "cwd": None, "user_vars": {}}],
            },
        ],
    },
]


class KittyRemoteTests(unittest.TestCase):
    def test_launch_argv_os_window_with_title_and_cwd(self) -> None:
        argv = kc.launch_argv(
            kind="os-window",
            cmd=["zmx", "attach", "win-1"],
            cwd="/tmp",
            tab_title="api",
        )
        self.assertEqual(
            argv,
            [
                "launch",
                "--type=os-window",
                "--tab-title",
                "api",
                "--cwd",
                "/tmp",
                "zmx",
                "attach",
                "win-1",
            ],
        )

    def test_launch_argv_skips_missing_cwd(self) -> None:
        argv = kc.launch_argv(
            kind="tab", cmd=["zmx"], cwd="/nope-not-a-dir-xyz", match="window_id:4"
        )
        self.assertNotIn("--cwd", argv)
        self.assertEqual(argv[:4], ["launch", "--type=tab", "--match", "window_id:4"])

    def test_launch_argv_split(self) -> None:
        argv = kc.launch_argv(
            kind="window", cmd=["zmx"], match="window_id:4", location="vsplit"
        )
        self.assertEqual(argv[argv.index("--location") + 1], "vsplit")

    def test_tab_match_names_the_tab_through_its_window(self) -> None:
        self.assertEqual(kc.tab_match(12), "window_id:12")

    def test_placement_from_args_ignores_kitten_path(self) -> None:
        # kitty passes the kitten's own path as args[0]
        self.assertEqual(kc.placement_from_args(["new_window.py"]), "tab")
        self.assertEqual(kc.placement_from_args(["new_window.py", "vsplit"]), "vsplit")
        self.assertEqual(kc.placement_from_args(["new_window.py", "hsplit"]), "hsplit")
        self.assertEqual(
            kc.placement_from_args(["/abs/path/new_window.py", "tab"]), "tab"
        )
        self.assertEqual(kc.placement_from_args([]), "tab")

    def test_launch_argv_sets_user_vars_at_launch(self) -> None:
        argv = kc.launch_argv(
            kind="tab", cmd=["zmx", "attach", "win-11111111"], user_vars=kc.context_vars("ctx-aaaaaaaa", "win-11111111")
        )
        self.assertEqual(
            argv,
            ["launch", "--type=tab", "--var", "kitty_context=ctx-aaaaaaaa", "--var", "kitty_window=win-11111111",
             "zmx", "attach", "win-11111111"],
        )

    def test_focus_argv(self) -> None:
        self.assertEqual(
            kc.focus_argv("ctx-aaaaaaaa"),
            [
                "focus-window",
                "--match",
                "var:^kitty_context$=^ctx\\-aaaaaaaa$ and not var:^kitty_host$=.+",
            ],
        )
        self.assertEqual(
            kc.focus_argv("ctx-aaaaaaaa", "user@[::1]"),
            [
                "focus-window",
                "--match",
                "var:^kitty_context$=^ctx\\-aaaaaaaa$ and var:^kitty_host$=^user@\\[::1\\]$",
            ],
        )
        # Verify kitty var: regex semantics (re.search on key and value, boolean and / not).
        import re as _re

        def match_var(user_vars: dict[str, str], expr: str) -> bool:
            key_pat, sep, val_pat = expr.partition("=")
            kp = _re.compile(key_pat)
            vp = _re.compile(val_pat) if sep and val_pat else None
            return any(
                kp.search(k) is not None and (vp is None or vp.search(v) is not None)
                for k, v in user_vars.items()
            )

        def eval_query(user_vars: dict[str, str], query: str) -> bool:
            for term in query.split(" and "):
                negated = term.startswith("not ")
                atom = term[4:] if negated else term
                self.assertTrue(atom.startswith("var:"), atom)
                hit = match_var(user_vars, atom[4:])
                if negated:
                    hit = not hit
                if not hit:
                    return False
            return True

        windows = {
            "local": {"kitty_context": "ctx-aaaaaaaa"},
            "local_empty_host": {"kitty_context": "ctx-aaaaaaaa", "kitty_host": ""},
            "dev": {"kitty_context": "ctx-aaaaaaaa", "kitty_host": "dev"},
            "dev2": {"kitty_context": "ctx-aaaaaaaa", "kitty_host": "dev2"},
            "dot": {"kitty_context": "ctx-aaaaaaaa", "kitty_host": "build.example"},
            "dot_x": {"kitty_context": "ctx-aaaaaaaa", "kitty_host": "buildXexample"},
            "ipv6": {"kitty_context": "ctx-aaaaaaaa", "kitty_host": "user@[::1]"},
            "prefix_ctx": {"kitty_context": "ctx-aaaaaaaa1"},
            "other_key": {"other_kitty_context": "ctx-aaaaaaaa"},
        }
        cases = (
            (None, {"local", "local_empty_host"}),
            ("dev", {"dev"}),
            ("build.example", {"dot"}),
            ("user@[::1]", {"ipv6"}),
        )
        for host_address, want in cases:
            with self.subTest(host_address=host_address):
                query = kc.focus_argv("ctx-aaaaaaaa", host_address)[2]
                got = {name for name, uv in windows.items() if eval_query(uv, query)}
                self.assertEqual(got, want)

    def test_windows_of_context_and_current(self) -> None:
        found = kc.windows_of_context(LS, "ctx-aaaaaaaa")
        self.assertEqual([w["id"] for w in found], [5, 7])
        self.assertEqual(kc.current_context_id(LS, 5), "ctx-aaaaaaaa")
        self.assertIsNone(kc.current_context_id(LS, 8))
        self.assertIsNone(kc.current_context_id(LS, None))
        self.assertIsNone(kc.window_cwd(LS, 99999))
        self.assertEqual(kc.window_cwd(LS, 5), "/src/app")


class FakeKitty:
    """Records kitten @ calls; hands out increasing window IDs for launches."""

    def __init__(self, ls_state: list) -> None:
        self.ls_state = ls_state
        self.calls: list[list[str]] = []
        self._next = 100

    def __call__(self, args: list[str]) -> str:
        self.calls.append(args)
        if args[0] in ("launch", "set-tab-title") and "--match" in args:
            # These commands match tabs, and kitty reads `id:N` as tab N before window N.
            expr = args[args.index("--match") + 1]
            assert not expr.startswith("id:"), f"{args[0]} --match {expr}: use kc.tab_match()"
        if args[0] == "ls":
            return json.dumps(self.ls_state)
        if args[0] == "launch":
            self._next += 1
            return str(self._next)
        return ""


class OpenContextTests(_StoreTest):
    def _ctx(self) -> Context:
        ctx = ops.new_context("api")
        ops.add_window(ctx, "editor", None)
        ops.add_window(ctx, "logs", None, tab_id=ctx.tabs[0].id)
        ops.add_window(ctx, "shell", None)
        for tab in ctx.tabs:
            for w in tab.windows:
                w.state = STATE_DETACHED
        storage.save(ctx)
        return ctx

    def test_opens_tabs_into_anchor_os_window_and_marks_open(self) -> None:
        ctx = self._ctx()
        fake = FakeKitty([])
        with mock.patch.object(kr, "_run", side_effect=fake):
            self.assertEqual(kr.open_context(ctx, anchor=1), "opened")
        launches = [c for c in fake.calls if c[0] == "launch"]
        # tab1: editor (new tab) + logs (split); tab2: shell (new tab). No os-window launches.
        self.assertEqual(
            [c[1] for c in launches], ["--type=tab", "--type=window", "--type=tab"]
        )
        self.assertIn("--match", launches[0])
        self.assertEqual(launches[0][launches[0].index("--match") + 1], "window_id:1")
        self.assertFalse(any("os-window" in c for c in launches))
        # Each window is tagged by the launch that creates it; there is no second call.
        self.assertFalse([c for c in fake.calls if c[0] == "set-user-vars"])
        stored = [w.id for t in ctx.tabs for w in t.windows]
        for c, win_id in zip(launches, stored):
            self.assertEqual([c[i + 1] for i, a in enumerate(c) if a == "--var"],
                             [f"kitty_context={ctx.id}", f"kitty_window={win_id}"])
        saved = storage.load(ctx.id)
        self.assertTrue(
            all(w.state == STATE_OPEN for t in saved.tabs for w in t.windows)
        )

    def test_focuses_instead_when_already_open(self) -> None:
        ctx = self._ctx()
        state = [
            {
                "id": 1,
                "tabs": [
                    {
                        "id": 2,
                        "windows": [{"id": 3, "user_vars": {"kitty_context": ctx.id}}],
                    }
                ],
            }
        ]
        fake = FakeKitty(state)
        with mock.patch.object(kr, "_run", side_effect=fake):
            self.assertEqual(kr.open_context(ctx, anchor=3), "focused")
        self.assertFalse(any(c[0] == "launch" for c in fake.calls))
        self.assertIn(kc.focus_argv(ctx.id), fake.calls)

    def test_kill_tolerates_window_already_closed_by_zmx_kill(self) -> None:
        # zmx kill ends the shell, kitty closes the window, then close-window finds nothing.
        ctx = ops.new_context("w")
        win = ops.add_window(ctx, "a", None)
        storage.save(ctx)
        state = [
            {
                "id": 1,
                "tabs": [
                    {
                        "id": 2,
                        "windows": [
                            {
                                "id": 54,
                                "user_vars": {
                                    "kitty_context": ctx.id,
                                    "kitty_window": win.id,
                                },
                            }
                        ],
                    }
                ],
            }
        ]

        def fake(args: list[str]) -> str:
            if args[0] == "ls":
                return json.dumps(state)
            if args[0] == "close-window":
                raise RuntimeError(
                    "kitten @ close-window --match failed: Error: No matching windows for expression: id:54"
                )
            return ""

        with mock.patch.object(kr, "_run", side_effect=fake), mock.patch.object(
            actions.subprocess, "run"
        ) as zmx_kill:
            self.assertTrue(actions.kill_window(54))
        zmx_kill.assert_called_once()
        self.assertEqual(zmx_kill.call_args[0][0][1:], ["kill", win.id])
        self.assertEqual(
            storage.load(ctx.id).tabs, []
        )  # the killed window is gone from the store

    def test_empty_context_gets_a_shell_and_placeholder_closes_only_after_launch(
        self,
    ) -> None:
        ctx = ops.new_context("empty")
        storage.save(ctx)  # no windows: what a killed-out context looks like on disk
        fake = FakeKitty(
            [{"id": 1, "tabs": [{"id": 2, "windows": [{"id": 5, "user_vars": {}}]}]}]
        )
        with mock.patch.object(kr, "_run", side_effect=fake):
            self.assertEqual(
                kr.open_context(ctx, anchor=5, close_anchor=True), "opened"
            )
        launches = [c for c in fake.calls if c[0] == "launch"]
        self.assertEqual(len(launches), 1)
        self.assertEqual(launches[0][launches[0].index("--match") + 1], "window_id:5")
        self.assertEqual(len(storage.load(ctx.id).tabs), 1)
        self.assertIn(["close-window", "--match", "id:5"], fake.calls)

    def test_placeholder_anchor_closed_only_when_asked(self) -> None:
        # cmd+n: the picker's own window (id 5) is an empty placeholder with no context.
        ctx = self._ctx()
        state = [
            {"id": 1, "tabs": [{"id": 2, "windows": [{"id": 5, "user_vars": {}}]}]}
        ]
        fake = FakeKitty(state)
        with mock.patch.object(kr, "_run", side_effect=fake):
            kr.open_context(ctx, anchor=5, close_anchor=True)
        closes = [c for c in fake.calls if c[0] == "close-window"]
        self.assertEqual(closes, [["close-window", "--match", "id:5"]])

        fake2 = FakeKitty(state)
        with mock.patch.object(kr, "_run", side_effect=fake2):
            kr.open_context(self._ctx(), anchor=5, close_anchor=False)
        self.assertFalse(any(c[0] == "close-window" for c in fake2.calls))

    def test_focus_from_placeholder_closes_it(self) -> None:
        ctx = self._ctx()
        state = [
            {
                "id": 1,
                "tabs": [
                    {
                        "id": 2,
                        "windows": [
                            {"id": 3, "user_vars": {"kitty_context": ctx.id}},
                            {"id": 5, "user_vars": {}},
                        ],
                    }
                ],
            }
        ]
        fake = FakeKitty(state)
        with mock.patch.object(kr, "_run", side_effect=fake):
            self.assertEqual(
                kr.open_context(ctx, anchor=5, close_anchor=True), "focused"
            )
        self.assertIn(["close-window", "--match", "id:5"], fake.calls)

    def test_create_context_is_detached_until_opened(self) -> None:
        ctx = actions.create_context()
        saved = storage.load(ctx.id)
        self.assertEqual(len(saved.tabs), 1)
        self.assertEqual(
            [w.state for t in saved.tabs for w in t.windows], [STATE_DETACHED]
        )

    def test_switch_detaches_and_closes_previous_context_anchor_last(self) -> None:
        # The user's window (anchor, id 3) belongs to context B; a split (id 4) is also B's.
        old = ops.new_context("old")
        a = ops.add_window(old, "a", None)
        b = ops.add_window(old, "b", None, tab_id=old.tabs[0].id)
        storage.save(old)
        state = [
            {
                "id": 1,
                "tabs": [
                    {
                        "id": 2,
                        "windows": [
                            {
                                "id": 3,
                                "user_vars": {
                                    "kitty_context": old.id,
                                    "kitty_window": a.id,
                                },
                            },
                            {
                                "id": 4,
                                "user_vars": {
                                    "kitty_context": old.id,
                                    "kitty_window": b.id,
                                },
                            },
                        ],
                    }
                ],
            }
        ]
        ctx = self._ctx()
        fake = FakeKitty(state)
        with mock.patch.object(kr, "_run", side_effect=fake):
            self.assertEqual(kr.open_context(ctx, anchor=3), "opened")
        closes = [c for c in fake.calls if c[0] == "close-window"]
        self.assertEqual(
            closes,
            [["close-window", "--match", "id:4"], ["close-window", "--match", "id:3"]],
        )
        saved_old = storage.load(old.id)
        self.assertTrue(
            all(w.state == STATE_DETACHED for t in saved_old.tabs for w in t.windows)
        )
        self.assertTrue(
            all(
                w.state == STATE_OPEN
                for t in storage.load(ctx.id).tabs
                for w in t.windows
            )
        )

    def test_switch_away_from_damaged_local_context_completes_cleanly(self) -> None:
        # Anchor (id 5) and sibling (id 6) belong to an open local context whose
        # store file is damaged on disk; window 8 is the picker tab.
        old_id = "ctx-deadbeef"
        damaged_path = os.path.join(self._tmp.name, f"{old_id}.json")
        with open(damaged_path, "w") as f:
            f.write("{ truncated")
        storage.add_open_id(old_id)

        ctx = self._ctx()
        state = [
            {
                "id": 1,
                "tabs": [
                    {
                        "id": 2,
                        "windows": [
                            {
                                "id": 5,
                                "user_vars": {
                                    "kitty_context": old_id,
                                    "kitty_window": "win-11111111",
                                },
                            },
                            {
                                "id": 6,
                                "user_vars": {
                                    "kitty_context": old_id,
                                    "kitty_window": "win-22222222",
                                },
                            },
                        ],
                    },
                    {
                        "id": 3,
                        "windows": [{"id": 8, "user_vars": {}}],
                    },
                ],
            }
        ]
        fake = FakeKitty(state)
        with mock.patch.object(kr, "_run", side_effect=fake):
            try:
                result = kr.open_context(ctx, anchor=5, close_window=8)
            except storage.StoreError as e:
                self.fail(
                    "L-021: open_context raised StoreError on damaged old ctx: "
                    + str(e)
                )

        self.assertEqual(result, "opened")
        launches = [c for c in fake.calls if c[0] == "launch"]
        self.assertEqual(len(launches), 3)
        closes = [c for c in fake.calls if c[0] == "close-window"]
        self.assertEqual(
            closes,
            [
                ["close-window", "--match", "id:6"],
                ["close-window", "--match", "id:5"],
                ["close-window", "--match", "id:8"],
            ],
        )
        open_ids = storage.load_open_ids()
        self.assertNotIn(old_id, open_ids)
        self.assertIn(ctx.id, open_ids)
        saved = storage.load(ctx.id)
        self.assertTrue(
            all(w.state == STATE_OPEN for t in saved.tabs for w in t.windows)
        )
        with open(damaged_path) as f:
            self.assertEqual(f.read(), "{ truncated")


class LifecycleTests(_StoreTest):
    def test_mark_closed_detaches_and_ignores_unknown(self) -> None:
        ctx = ops.new_context("x")
        win = ops.add_window(ctx, "a", None)
        storage.save(ctx)
        self.assertTrue(actions.mark_closed(ctx.id, win.id))
        self.assertEqual(storage.load(ctx.id).tabs[0].windows[0].state, STATE_DETACHED)
        self.assertFalse(
            actions.mark_closed(ctx.id, "win-00000000")
        )  # killed earlier: no-op
        self.assertFalse(actions.mark_closed("ctx-00000000", win.id))

    def test_rename_context(self) -> None:
        ctx = ops.new_context("old")
        storage.save(ctx)
        actions.rename_context(ctx.id, "new")
        self.assertEqual(storage.load(ctx.id).label, "new")
        self.assertRaises(KeyError, actions.rename_context, "ctx-00000000", "x")


class NewBehaviourTests(_StoreTest):
    def test_open_ids_roundtrip_and_order(self) -> None:
        self.assertEqual(storage.load_open_ids(), [])
        storage.add_open_id("ctx-00000001")
        storage.add_open_id("ctx-00000002")
        storage.add_open_id("ctx-00000001")  # no duplicates
        self.assertEqual(storage.load_open_ids(), ["ctx-00000001", "ctx-00000002"])
        storage.remove_open_id("ctx-00000001")
        self.assertEqual(storage.load_open_ids(), ["ctx-00000002"])
        # the open list is not a context
        self.assertEqual(storage.list_all(), [])

    def _reattach_fixture(self):
        ctx = ops.new_context("api")
        a = ops.add_window(ctx, "editor", None)
        b = ops.add_window(ctx, "logs", None, tab_id=ctx.tabs[0].id)  # split in tab 1
        c = ops.add_window(ctx, "shell", None)  # tab 2
        ops.set_state(ctx, b.id, STATE_DETACHED)
        ops.set_state(ctx, c.id, STATE_DETACHED)
        storage.save(ctx)
        state = [
            {
                "id": 1,
                "tabs": [
                    {
                        "id": 2,
                        "windows": [
                            {"id": 5, "user_vars": {"kitty_context": ctx.id, "kitty_window": a.id}}
                        ],
                    }
                ],
            }
        ]
        return ctx, a, b, c, state

    def test_open_of_an_open_context_only_focuses(self) -> None:
        # No automatic restore: detached windows stay detached until reattached on purpose.
        ctx, a, b, c, state = self._reattach_fixture()
        fake = FakeKitty(state)
        with mock.patch.object(kr, "_run", side_effect=fake):
            self.assertEqual(kr.open_context(ctx, anchor=5), "focused")
        self.assertFalse(any(c_[0] == "launch" for c_ in fake.calls))
        self.assertEqual(
            {w.id: w.state for t in storage.load(ctx.id).tabs for w in t.windows},
            {a.id: STATE_OPEN, b.id: STATE_DETACHED, c.id: STATE_DETACHED},
        )

    def test_reattach_window_beside_its_open_sibling(self) -> None:
        ctx, a, b, c, state = self._reattach_fixture()
        fake = FakeKitty(state)
        with mock.patch.object(kr, "_run", side_effect=fake):
            self.assertEqual(kr.reattach_window(ctx.id, b.id), "reattached")
        launches = [c_ for c_ in fake.calls if c_[0] == "launch"]
        self.assertEqual(len(launches), 1)
        self.assertEqual(launches[0][1], "--type=window")
        self.assertEqual(launches[0][launches[0].index("--match") + 1], "window_id:5")
        states = {w.id: w.state for t in storage.load(ctx.id).tabs for w in t.windows}
        self.assertEqual(states[b.id], STATE_OPEN)
        self.assertEqual(states[c.id], STATE_DETACHED)  # only the one chosen came back

    def test_reattach_window_as_new_tab_when_its_tab_has_nothing_open(self) -> None:
        ctx, a, b, c, state = self._reattach_fixture()
        fake = FakeKitty(state)
        with mock.patch.object(kr, "_run", side_effect=fake):
            kr.reattach_window(ctx.id, c.id)
        launches = [c_ for c_ in fake.calls if c_[0] == "launch"]
        self.assertEqual(launches[0][1], "--type=tab")
        self.assertEqual(launches[0][launches[0].index("--match") + 1], "window_id:5")

    def test_reattach_refuses_a_closed_context_and_an_open_window(self) -> None:
        ctx, a, b, c, state = self._reattach_fixture()
        with mock.patch.object(kr, "_run", side_effect=FakeKitty([])):
            with self.assertRaises(RuntimeError):
                kr.reattach_window(ctx.id, b.id)
        with mock.patch.object(kr, "_run", side_effect=FakeKitty(state)):
            with self.assertRaises(RuntimeError):
                kr.reattach_window(ctx.id, a.id)

    def test_detached_windows_lists_only_windows_not_open(self) -> None:
        ctx, a, b, c, state = self._reattach_fixture()
        other = ops.new_context("closed one")
        d = ops.add_window(other, "d", None)
        ops.set_state(other, d.id, STATE_DETACHED)
        storage.save(other)
        items = actions.detached_windows(state)
        self.assertEqual(
            sorted((i["win_id"], i["ctx_open"]) for i in items),
            sorted([(b.id, True), (c.id, True), (d.id, False)]),
        )

    def test_prune_removes_from_store_ends_zmx_and_refuses_open(self) -> None:
        ctx, a, b, c, state = self._reattach_fixture()
        with mock.patch.object(actions.subprocess, "run") as zmx, mock.patch.object(
            kr, "_run", side_effect=FakeKitty(state)
        ):
            actions.prune_window(ctx.id, c.id)
            with self.assertRaises(RuntimeError):
                actions.prune_window(ctx.id, a.id)  # open: refused
        zmx.assert_called_once()
        self.assertEqual(zmx.call_args[0][0][1:], ["kill", c.id])
        remaining = [w.id for t in storage.load(ctx.id).tabs for w in t.windows]
        self.assertNotIn(c.id, remaining)
        self.assertIn(a.id, remaining)

    def test_new_os_window_for_startup_restore(self) -> None:
        ctx = ops.new_context("api")
        ops.add_window(ctx, "editor", None)
        ops.add_window(ctx, "logs", None, tab_id=ctx.tabs[0].id)
        storage.save(ctx)
        fake = FakeKitty([])
        with mock.patch.object(kr, "_run", side_effect=fake):
            self.assertEqual(
                kr.open_context(ctx, anchor=None, new_os_window=True), "opened"
            )
        launches = [c for c in fake.calls if c[0] == "launch"]
        self.assertEqual(
            [c[1] for c in launches], ["--type=os-window", "--type=window"]
        )
        self.assertEqual(launches[1][launches[1].index("--match") + 1], "window_id:101")
        self.assertIn(storage.load_open_ids(), [[ctx.id]])

    def test_kill_context_closes_windows_anchor_last_and_deletes(self) -> None:
        ctx = ops.new_context("gone")
        a = ops.add_window(ctx, "a", None)
        b = ops.add_window(ctx, "b", None)
        storage.save(ctx)
        storage.add_open_id(ctx.id)
        state = [
            {
                "id": 1,
                "tabs": [
                    {
                        "id": 2,
                        "windows": [
                            {
                                "id": 3,
                                "user_vars": {
                                    "kitty_context": ctx.id,
                                    "kitty_window": a.id,
                                },
                            },
                            {
                                "id": 4,
                                "user_vars": {
                                    "kitty_context": ctx.id,
                                    "kitty_window": b.id,
                                },
                            },
                        ],
                    }
                ],
            }
        ]
        fake = FakeKitty(state)
        with mock.patch.object(kr, "_run", side_effect=fake), mock.patch.object(
            actions.subprocess, "run"
        ) as zmx_kill:
            self.assertEqual(actions.kill_context(ctx.id, anchor=3), 2)
        self.assertIsNone(storage.load(ctx.id))
        self.assertEqual(storage.load_open_ids(), [])
        killed = [c[0][0][1:] for c in zmx_kill.call_args_list]
        self.assertEqual(killed, [["kill", a.id, b.id]])
        closes = [c for c in fake.calls if c[0] == "close-window"]
        self.assertEqual(
            closes,
            [["close-window", "--match", "id:4"], ["close-window", "--match", "id:3"]],
        )

    def test_default_context_labels_skip_existing_names(self) -> None:
        ctx1 = actions.create_context()
        ctx2 = actions.create_context()
        self.assertEqual((ctx1.label, ctx2.label), ("context 1", "context 2"))
        storage.delete(ctx1.id)
        ctx3 = actions.create_context()
        self.assertEqual(ctx3.label, "context 3")
        ctx4 = actions.create_context()
        self.assertEqual(ctx4.label, "context 4")

    def test_close_context_window_detaches_and_leaves_plain_windows(self) -> None:
        ctx = ops.new_context("api")
        a = ops.add_window(ctx, "a", None)
        b = ops.add_window(ctx, "b", None, tab_id=ctx.tabs[0].id)
        storage.save(ctx)
        storage.add_open_id(ctx.id)
        state = [
            {
                "id": 1,
                "tabs": [
                    {
                        "id": 2,
                        "windows": [
                            {
                                "id": 3,
                                "user_vars": {
                                    "kitty_context": ctx.id,
                                    "kitty_window": a.id,
                                },
                            },
                            {
                                "id": 4,
                                "user_vars": {
                                    "kitty_context": ctx.id,
                                    "kitty_window": b.id,
                                },
                            },
                            {
                                "id": 9,
                                "user_vars": {},
                            },  # plain shell in the same OS window
                        ],
                    }
                ],
            }
        ]
        fake = FakeKitty(state)
        with mock.patch.object(kr, "_run", side_effect=fake):
            self.assertEqual(actions.close_context_window(anchor=3), 2)
        closes = [c for c in fake.calls if c[0] == "close-window"]
        self.assertEqual(
            closes,
            [["close-window", "--match", "id:4"], ["close-window", "--match", "id:3"]],
        )
        self.assertTrue(
            all(
                w.state == STATE_DETACHED
                for t in storage.load(ctx.id).tabs
                for w in t.windows
            )
        )
        self.assertEqual(storage.load_open_ids(), [])
        self.assertEqual(
            storage.load(ctx.id).tabs[0].windows[0].id, a.id
        )  # still in the store

    def test_close_context_window_damaged_local_store_closes_and_removes_open_id(self) -> None:
        ctx_id = "ctx-deadbeef"
        damaged_path = os.path.join(self._tmp.name, f"{ctx_id}.json")
        with open(damaged_path, "w") as f:
            f.write("{ truncated")
        storage.add_open_id(ctx_id)
        state = [
            {
                "id": 1,
                "tabs": [
                    {
                        "id": 2,
                        "windows": [
                            {
                                "id": 5,
                                "user_vars": {
                                    "kitty_context": ctx_id,
                                    "kitty_window": "win-11111111",
                                },
                            },
                            {
                                "id": 6,
                                "user_vars": {
                                    "kitty_context": ctx_id,
                                    "kitty_window": "win-22222222",
                                },
                            },
                            {
                                "id": 9,
                                "user_vars": {},
                            },
                        ],
                    }
                ],
            }
        ]
        fake = FakeKitty(state)
        with mock.patch.object(kr, "_run", side_effect=fake):
            try:
                closed = actions.close_context_window(anchor=5)
            except storage.StoreError as e:
                self.fail(
                    "L-025: close_context_window raised StoreError: " + str(e)
                )

        self.assertEqual(closed, 2)
        closes = [c for c in fake.calls if c[0] == "close-window"]
        self.assertEqual(
            closes,
            [
                ["close-window", "--match", "id:6"],
                ["close-window", "--match", "id:5"],
            ],
        )
        self.assertNotIn(ctx_id, storage.load_open_ids())
        with open(damaged_path) as f:
            self.assertEqual(f.read(), "{ truncated")


    def test_switch_only_touches_the_anchors_os_window(self) -> None:
        # The old context has a window in this OS window (the anchor) and one in another OS window.
        old = ops.new_context("old")
        a = ops.add_window(old, "a", None)
        c = ops.add_window(old, "c", None)
        storage.save(old)
        storage.add_open_id(old.id)
        state = [
            {
                "id": 1,
                "tabs": [
                    {
                        "id": 2,
                        "windows": [
                            {"id": 3, "user_vars": {"kitty_context": old.id, "kitty_window": a.id}}
                        ],
                    }
                ],
            },
            {
                "id": 10,
                "tabs": [
                    {
                        "id": 11,
                        "windows": [
                            {"id": 12, "user_vars": {"kitty_context": old.id, "kitty_window": c.id}}
                        ],
                    }
                ],
            },
        ]
        ctx = ops.new_context("new")
        ops.add_window(ctx, "shell", None)
        storage.save(ctx)
        fake = FakeKitty(state)
        with mock.patch.object(kr, "_run", side_effect=fake):
            kr.open_context(ctx, anchor=3)
        closes = [c_ for c_ in fake.calls if c_[0] == "close-window"]
        self.assertEqual(closes, [["close-window", "--match", "id:3"]])  # never id:12
        saved_old = storage.load(old.id)
        states = {w.id: w.state for t in saved_old.tabs for w in t.windows}
        self.assertEqual(states, {a.id: STATE_DETACHED, c.id: STATE_OPEN})
        self.assertIn(old.id, storage.load_open_ids())  # still open in the other OS window


    def test_picker_window_is_closed_when_done_on_both_paths(self) -> None:
        # The picker runs in its own tab (window 8), anchored to the user's window (5).
        ctx = ops.new_context("api")
        ops.add_window(ctx, "editor", None)
        storage.save(ctx)
        fake = FakeKitty([{"id": 1, "tabs": [{"id": 2, "windows": [{"id": 5, "user_vars": {}}]}, {"id": 3, "windows": [{"id": 8, "user_vars": {}}]}]}])
        with mock.patch.object(kr, "_run", side_effect=fake):
            kr.open_context(ctx, anchor=5, close_window=8)
        self.assertEqual(fake.calls[-1], ["close-window", "--match", "id:8"])
        self.assertTrue(any(c_[0] == "launch" and "window_id:5" in c_ for c_ in fake.calls))  # opened into the anchor

        other = ops.new_context("open one")
        w = ops.add_window(other, "w", None)
        storage.save(other)
        state = [{"id": 1, "tabs": [{"id": 2, "windows": [
            {"id": 3, "user_vars": {"kitty_context": other.id, "kitty_window": w.id}},
            {"id": 8, "user_vars": {}}]}]}]
        fake2 = FakeKitty(state)
        with mock.patch.object(kr, "_run", side_effect=fake2):
            self.assertEqual(kr.open_context(other, anchor=5, close_window=8), "focused")
        self.assertIn(["close-window", "--match", "id:8"], fake2.calls)


class ChooseTests(unittest.TestCase):
    def test_fzf_args_include_expect_keys_only_when_asked(self) -> None:
        from contexts import choose as ch

        self.assertNotIn("--expect", ch.fzf_args("open> "))
        args = ch.fzf_args("detached> ", expect=("ctrl-x", "f3"))
        self.assertEqual(args[args.index("--expect") + 1], "ctrl-x,f3")
        self.assertEqual(args[args.index("--with-nth") + 1], "2..")

    def test_a_header_is_passed_to_fzf_and_printed_by_the_numbered_prompt(self) -> None:
        from contexts import choose as ch

        self.assertNotIn("--header", ch.fzf_args("x> "))
        args = ch.fzf_args("x> ", header="skipped ctx-00000001.json: broken")
        self.assertEqual(args[args.index("--header") + 1], "skipped ctx-00000001.json: broken")
        with mock.patch.object(ch, "fzf_bin", return_value=None), mock.patch("builtins.input", return_value="1"), \
                mock.patch("builtins.print") as out:
            self.assertEqual(ch.choose(["a"], "x> ", header="skipped ctx-00000001.json: broken"), (None, 0))
        self.assertEqual(out.call_args_list[0][0][0], "skipped ctx-00000001.json: broken")

    def test_parse_fzf_output(self) -> None:
        from contexts import choose as ch

        self.assertEqual(ch.parse_fzf_output("3\tlabel\n"), (None, 3))
        self.assertEqual(ch.parse_fzf_output("ctrl-x\n4\tlabel\n", ("ctrl-x",)), ("ctrl-x", 4))
        self.assertEqual(ch.parse_fzf_output("\n2\tlabel\n", ("ctrl-x",)), (None, 2))  # Enter
        self.assertEqual(ch.parse_fzf_output("\n", ("ctrl-x",)), (None, None))

    def test_items_that_come_later_are_added_to_the_list(self) -> None:
        from contexts import choose as ch

        with tempfile.TemporaryDirectory() as tmp:
            fzf = pathlib.Path(tmp) / "fzf"
            # Shows the first row before the second exists, then picks the last one it was given.
            fzf.write_text(f"#!/bin/sh\nread -r row; echo > {tmp}/shown; while read -r row; do last=$row; done; echo \"$last\"\n")
            fzf.chmod(0o755)

            def more():
                deadline = time.monotonic() + 5
                while not os.path.exists(f"{tmp}/shown") and time.monotonic() < deadline:
                    time.sleep(0.01)
                yield "late" if os.path.exists(f"{tmp}/shown") else "the first row was held back"
                yield "two\nlines"

            with mock.patch.object(ch, "fzf_bin", return_value=str(fzf)):
                self.assertEqual(ch.choose(["a"], "x> ", more=more()), (None, 2))
        with mock.patch.object(ch, "fzf_bin", return_value=None), mock.patch("builtins.input", return_value="2"), mock.patch("builtins.print"):
            self.assertEqual(ch.choose(["a"], "x> ", more=iter(["b"])), (None, 1))

    def test_a_pick_does_not_wait_for_items_that_never_come(self) -> None:
        from contexts import choose as ch
        import threading

        never = threading.Event()
        self.addCleanup(never.set)

        def more():
            never.wait(20)
            yield "late"

        with tempfile.TemporaryDirectory() as tmp:
            fzf = pathlib.Path(tmp) / "fzf"
            fzf.write_text('#!/bin/sh\nread -r row; echo "$row"\n')
            fzf.chmod(0o755)
            started = time.monotonic()
            with mock.patch.object(ch, "fzf_bin", return_value=str(fzf)):
                self.assertEqual(ch.choose(["a"], "x> ", more=more()), (None, 0))
            self.assertLess(time.monotonic() - started, 10)

    def test_numbered_fallback_when_fzf_missing(self) -> None:
        from contexts import choose as ch

        with mock.patch.object(ch, "fzf_bin", return_value=None), mock.patch("builtins.input", return_value="2"), mock.patch("builtins.print"):
            self.assertEqual(ch.choose(["a", "b", "c"], "x> "), (None, 1))
        with mock.patch.object(ch, "fzf_bin", return_value=None), mock.patch("builtins.input", return_value=""), mock.patch("builtins.print"):
            self.assertIsNone(ch.choose(["a"], "x> "))

    def test_fzf_cancel_returns_none(self) -> None:
        from contexts import choose as ch

        res = mock.Mock(returncode=130, stdout="")
        with mock.patch.object(ch, "fzf_bin", return_value="/bin/fzf"), mock.patch.object(ch.subprocess, "run", return_value=res):
            self.assertIsNone(ch.choose(["a"], "x> "))

    def test_numbered_fallback_eof_cancels_cleanly(self) -> None:
        from contexts import choose as ch, menu

        with mock.patch.object(ch, "fzf_bin", return_value=None), mock.patch("builtins.input", side_effect=EOFError), \
                mock.patch("builtins.print"):
            try:
                picked = ch.choose(["a", "b"], "x> ")
            except EOFError:
                self.fail("L-011: choose numbered fallback raised EOFError on Ctrl+D")
            self.assertIsNone(picked)

        caller = menu.Caller(anchor=5, self_id=8)
        with mock.patch.object(ch, "fzf_bin", return_value=None), mock.patch("builtins.input", side_effect=EOFError), \
                mock.patch("builtins.print") as out:
            ok = menu.run(None, caller, menu.default_ui())
        self.assertTrue(ok, "L-011: menu.run treated numbered fallback EOF as failure")
        self.assertFalse(
            any(call.args and str(call.args[0]).startswith("Failed:") for call in out.call_args_list),
            "L-011: menu.run printed Failed on numbered fallback EOF",
        )

    def test_fzf_labels_with_newlines_are_not_split_into_extra_items(self) -> None:
        from contexts import choose as ch

        def run_selecting(items: list[str], select_entry_index: int) -> tuple[str | None, int] | None:
            """Invoke choose() with a fake fzf that inspects the protocol and picks one entry."""
            def fake_fzf(cmd, *, input=None, capture_output=False, text=False, **_kw):
                delim = "\0" if "--read0" in cmd else "\n"
                trimmed = input[:-1] if input and input.endswith(delim) else (input or "")
                entries = trimmed.split(delim) if trimmed else []
                self.assertEqual(
                    len(entries),
                    len(items),
                    "L-029: choose split newline label into extra fzf items",
                )
                out_delim = "\0" if "--print0" in cmd else "\n"
                picked = entries[select_entry_index]
                return mock.Mock(returncode=0, stdout=picked + out_delim)

            with mock.patch.object(ch, "fzf_bin", return_value="/bin/fzf"), \
                    mock.patch.object(ch.subprocess, "run", side_effect=fake_fzf):
                return ch.choose(items, "context> ")

        # Case 1: continuation line mimics "<other_index>\t<text>" (wrong-index injection).
        items_injected = ["alpha\n1\tinjected", "beta"]
        self.assertEqual(
            run_selecting(items_injected, 0),
            (None, 0),
            "L-029: selecting newline label returned wrong index",
        )
        self.assertEqual(
            run_selecting(items_injected, 1),
            (None, 1),
            "L-029: selecting second item after newline label failed",
        )

        # Case 2: continuation line has no numeric prefix (ValueError in parse_fzf_output if split).
        items_plain = ["alpha\ncontinuation", "beta"]
        self.assertEqual(
            run_selecting(items_plain, 0),
            (None, 0),
            "L-029: selecting newline label failed to return item 0",
        )

        # Case 3: carriage return / CRLF in a label must also stay a single item.
        items_crlf = ["alpha\r\n1\tinjected", "beta"]
        self.assertEqual(
            run_selecting(items_crlf, 0),
            (None, 0),
            "L-029: selecting CRLF label returned wrong index",
        )

        # Case 4: verify --expect output parsing still works when labels contain newlines.
        def fake_fzf_expect(cmd, *, input=None, capture_output=False, text=False, **_kw):
            delim = "\0" if "--read0" in cmd else "\n"
            trimmed = input[:-1] if input and input.endswith(delim) else (input or "")
            entries = trimmed.split(delim) if trimmed else []
            self.assertEqual(
                len(entries),
                len(items_injected),
                "L-029: choose split newline label into extra fzf items",
            )
            out_delim = "\0" if "--print0" in cmd else "\n"
            return mock.Mock(returncode=0, stdout="ctrl-x" + out_delim + entries[0] + out_delim)

        with mock.patch.object(ch, "fzf_bin", return_value="/bin/fzf"), \
                mock.patch.object(ch.subprocess, "run", side_effect=fake_fzf_expect):
            self.assertEqual(
                ch.choose(items_injected, "detached> ", expect=("ctrl-x", "f3")),
                ("ctrl-x", 0),
                "L-029: expect selection on newline label returned wrong result",
            )

        # If real fzf is installed, also verify end-to-end with `fzf --filter` that matching the
        # continuation text selects item 0 rather than returning index 1 or crashing.
        real_fzf = ch.fzf_bin()
        if real_fzf:
            real_run = subprocess.run

            def run_with_filter(query: str):
                def _wrapped(cmd, **kw):
                    return real_run([*cmd, "--filter", query], **kw)
                return _wrapped

            with mock.patch.object(ch, "fzf_bin", return_value=real_fzf), \
                    mock.patch.object(ch.subprocess, "run", side_effect=run_with_filter("injected")):
                picked = ch.choose(items_injected, "context> ")
            self.assertEqual(
                picked,
                (None, 0),
                "L-029: real fzf returned wrong index for newline label",
            )

            items_tab = ["alpha\nnotanumber\tcontinuation", "beta"]
            with mock.patch.object(ch, "fzf_bin", return_value=real_fzf), \
                    mock.patch.object(ch.subprocess, "run", side_effect=run_with_filter("continuation")):
                try:
                    picked_tab = ch.choose(items_tab, "context> ")
                except ValueError as e:
                    self.fail(
                        "L-029: choose raised ValueError on newline label: " + str(e)
                    )
            self.assertEqual(
                picked_tab,
                (None, 0),
                "L-029: real fzf returned wrong index for tab continuation",
            )

    def test_numbered_fallback_unicode_superscript_digit_cancels_cleanly(self) -> None:
        from contexts import choose as ch, menu

        for raw in ("\u00b2", "\u2082"):
            with self.subTest(raw=raw):
                with mock.patch.object(ch, "fzf_bin", return_value=None), \
                        mock.patch("builtins.input", return_value=raw), \
                        mock.patch("builtins.print"):
                    try:
                        picked = ch.choose(["a", "b"], "x> ")
                    except ValueError:
                        self.fail("L-030: choose raised ValueError on Unicode superscript digit")
                    self.assertIsNone(
                        picked,
                        "L-030: choose did not cancel on Unicode superscript digit",
                    )

        caller = menu.Caller(anchor=5, self_id=8)
        with mock.patch.object(ch, "fzf_bin", return_value=None), \
                mock.patch("builtins.input", return_value="\u00b2"), \
                mock.patch("builtins.print") as out:
            ok = menu.run(None, caller, menu.default_ui())
        self.assertTrue(ok, "L-030: menu.run failed on Unicode superscript digit")
        self.assertFalse(
            any(call.args and str(call.args[0]).startswith("Failed:") for call in out.call_args_list),
            "L-030: menu.run printed Failed on Unicode superscript digit",
        )


class RestoreFidelityTests(_StoreTest):
    def test_restored_split_keeps_its_direction(self) -> None:
        ctx = ops.new_context("api")
        ops.add_window(ctx, "editor", None)
        ops.add_window(ctx, "logs", None, tab_id=ctx.tabs[0].id, placement="hsplit")
        storage.save(ctx)
        fake = FakeKitty([])
        with mock.patch.object(kr, "_run", side_effect=fake):
            kr.open_context(ctx, anchor=1)
        splits = [c_ for c_ in fake.calls if c_[0] == "launch" and c_[1] == "--type=window"]
        self.assertEqual(splits[0][splits[0].index("--location") + 1], "hsplit")

    def test_placement_survives_a_round_trip_and_old_files_default(self) -> None:
        ctx = ops.new_context("api")
        ops.add_window(ctx, "editor", None)
        ops.add_window(ctx, "logs", None, tab_id=ctx.tabs[0].id, placement="vsplit")
        storage.save(ctx)
        loaded = storage.load(ctx.id)
        self.assertEqual([w.placement for w in loaded.tabs[0].windows], [None, "vsplit"])
        # a file written before placement existed still loads
        path = os.path.join(self._tmp.name, f"{ctx.id}.json")
        with open(path) as f:
            data = json.load(f)
        for w in data["tabs"][0]["windows"]:
            w.pop("placement", None)
        with open(path, "w") as f:
            json.dump(data, f)
        self.assertEqual([w.placement for w in storage.load(ctx.id).tabs[0].windows], [None, None])


class NewWindowTests(_StoreTest):
    def test_split_and_tab_launch_into_the_tab_holding_the_anchor_window(self) -> None:
        ctx = ops.new_context("api")
        a = ops.add_window(ctx, "editor", None)
        storage.save(ctx)
        # Window 3 sits in tab 2; a different tab also has id 3.
        state = [{"id": 1, "tabs": [
            {"id": 2, "windows": [{"id": 3, "user_vars": {"kitty_context": ctx.id, "kitty_window": a.id}}]},
            {"id": 3, "windows": [{"id": 4, "user_vars": {}}]},
        ]}]
        fake = FakeKitty(state)
        with mock.patch.object(kr, "_run", side_effect=fake):
            actions.new_window(3, where="vsplit")
            actions.new_window(3, where="tab")
        launches = [c for c in fake.calls if c[0] == "launch"]
        self.assertEqual([c[1] for c in launches], ["--type=window", "--type=tab"])
        for c in launches:
            self.assertEqual(c[c.index("--match") + 1], "window_id:3")
        saved = storage.load(ctx.id)
        self.assertEqual([len(t.windows) for t in saved.tabs], [2, 1])  # split joined a's tab

    def test_a_new_tab_or_split_starts_in_the_directory_kitty_reports_for_its_source_window(self) -> None:
        ctx = ops.new_context("api")
        a = ops.add_window(ctx, "editor", None)
        storage.save(ctx)
        here = self._tmp.name  # a directory that exists on this machine
        linked = {"kitty_context": ctx.id, "kitty_window": a.id}
        fake = FakeKitty([{"id": 1, "tabs": [{"id": 2, "windows": [{"id": 3, "cwd": here, "user_vars": linked}]}]}])
        with mock.patch.object(kr, "_run", side_effect=fake):
            actions.new_window(3, where="vsplit")
            actions.new_window(3, where="tab")
        launches = [c for c in fake.calls if c[0] == "launch"]
        self.assertEqual([c[c.index("--cwd") + 1] for c in launches], [here, here])
        saved = storage.load(ctx.id)
        self.assertEqual([w.cwd for t in saved.tabs for w in t.windows], [None, here, here])

    def test_creating_a_new_local_context_records_it_in_open_ids(self) -> None:
        state = [{"id": 1, "tabs": [{"id": 2, "windows": [{"id": 5, "user_vars": {}}]}]}]
        fake = FakeKitty(state)
        with mock.patch.object(kr, "_run", side_effect=fake):
            ctx_id = actions.new_window(5, where="tab")
        self.assertIsNotNone(storage.load(ctx_id))
        self.assertIn(
            ctx_id,
            storage.load_open_ids(),
            "L-013: new local context from new_window missing in _open.json",
        )


class FakeBoss:
    """Stands in for kitty's Boss: runs call_remote_control against a FakeKitty and records show_error."""

    def __init__(self, fake: "FakeKitty", window_ids: tuple[int, ...] = ()) -> None:
        self.fake = fake
        self.window_id_map = {i: f"<kitty window {i}>" for i in window_ids}
        self.self_windows: list[object] = []
        self.errors: list[tuple[str, str]] = []
        self.shown_while_handling_an_exception = False

    def call_remote_control(self, self_window: object, args: tuple[str, ...]) -> object:
        self.self_windows.append(self_window)
        return self.fake(list(args))

    def show_error(self, title: str, msg: str) -> None:
        # kitty's error window offers a traceback when called while an exception is being handled.
        if sys.exc_info()[0] is not None:
            self.shown_while_handling_an_exception = True
        self.errors.append((title, msg))


class InsideKittyTests(_StoreTest):
    def test_run_goes_through_the_boss_inside_the_block_and_a_subprocess_outside(self) -> None:
        fake = FakeKitty([{"id": 1, "tabs": []}])
        boss = FakeBoss(fake, window_ids=(7,))
        with mock.patch.object(kr.subprocess, "run") as sub_run:
            with kr.inside_kitty(boss, 7):
                self.assertEqual(kr.ls(), [{"id": 1, "tabs": []}])
            sub_run.assert_not_called()
            self.assertEqual(boss.self_windows, ["<kitty window 7>"])
            sub_run.return_value = mock.Mock(returncode=0, stdout="[]", stderr="")
            self.assertEqual(kr.ls(), [])
            self.assertEqual(sub_run.call_args[0][0][1:], ["@", "ls"])

    def test_block_ends_even_when_the_command_fails(self) -> None:
        boss = FakeBoss(FakeKitty([]))
        boss.call_remote_control = mock.Mock(side_effect=ValueError("No matching windows for expression: id:9"))
        with self.assertRaises(RuntimeError) as cm, kr.inside_kitty(boss, None):
            kr._run(["close-window", "--match", "id:9"])
        self.assertIn("No matching windows", str(cm.exception))
        self.assertIsNone(kr._inside)

    def test_a_window_that_is_already_gone_is_tolerated_inside_kitty_too(self) -> None:
        boss = FakeBoss(FakeKitty([]))
        boss.call_remote_control = mock.Mock(side_effect=ValueError("No matching windows for expression: id:9"))
        with kr.inside_kitty(boss, None):
            kr.run_close(9)  # must not raise

    def test_non_text_results_become_empty_output(self) -> None:
        boss = FakeBoss(FakeKitty([]))
        boss.call_remote_control = mock.Mock(return_value=None)
        with kr.inside_kitty(boss, None):
            self.assertEqual(kr._run(["close-window", "--match", "id:1"]), "")

    def test_picker_os_window_is_granted_remote_control(self) -> None:
        fake = FakeKitty([])
        with mock.patch.object(kr, "_run", side_effect=fake):
            kr.launch_picker_os_window()
        argv = fake.calls[0]
        self.assertEqual(argv[:3], ["launch", "--type=os-window", "--allow-remote-control"])
        self.assertEqual(os.path.basename(argv[3]), "kitty")
        self.assertEqual(argv[4], "+launch")
        self.assertTrue(argv[5].endswith("context_picker.py"))
        self.assertEqual(argv[6:], ["--command", "select"])

    def test_zmx_kill_wait_is_bounded(self) -> None:
        with mock.patch.object(actions.subprocess, "run", side_effect=subprocess.TimeoutExpired("zmx", 5)) as run:
            actions._kill_zmx("win-11111111")  # a hung zmx must not raise or block
        self.assertEqual(run.call_args.kwargs["timeout"], actions.ZMX_KILL_TIMEOUT)


CONFIG_DIR = pathlib.Path(__file__).resolve().parent.parent


def load_kitten(name: str) -> dict:
    """Load a kitten file the way kitty does: exec its source, with kitty's own module stubbed."""
    def result_handler(no_ui: bool = False, **kw: object):
        def wrap(f):
            f.no_ui = no_ui
            return f
        return wrap

    stub = types.ModuleType("kittens.tui.handler")
    stub.result_handler = result_handler
    stubs = {"kittens": types.ModuleType("kittens"), "kittens.tui": types.ModuleType("kittens.tui"), "kittens.tui.handler": stub}
    path = CONFIG_DIR / name
    g: dict = {"__name__": "kitten"}
    with mock.patch.dict(sys.modules, stubs), mock.patch.object(sys, "path", list(sys.path)):
        exec(compile(path.read_text(), str(path), "exec"), g)
    return g


class KittenFileTests(_StoreTest):
    """Each key-bound kitten file, run the way kitty runs it: handle_result(args, answer, window id, boss)."""

    def _one_window_context(self) -> tuple[Context, Window, list]:
        ctx = ops.new_context("api")
        a = ops.add_window(ctx, "editor", None)
        storage.save(ctx)
        state = [{"id": 1, "tabs": [{"id": 2, "title": "shell", "windows": [
            {"id": 5, "user_vars": {"kitty_context": ctx.id, "kitty_window": a.id}},
            {"id": 6, "user_vars": {}}]}]}]
        return ctx, a, state

    def test_keybound_kittens_have_no_ui_and_the_rename_kittens_keep_their_overlay(self) -> None:
        for name in ("new_window.py", "window_kill.py", "close_context_window.py", "new_context_window.py"):
            with self.subTest(kitten=name):
                kitten = load_kitten(name)
                self.assertTrue(kitten["handle_result"].no_ui)
                self.assertTrue(callable(kitten["main"]))  # kitty looks up `main` even when it never calls it
        for name in ("context_rename.py", "context_tab_rename.py"):
            with self.subTest(kitten=name):
                kitten = load_kitten(name)
                self.assertFalse(getattr(kitten["handle_result"], "no_ui", False))
                self.assertTrue(callable(kitten["main"]))

    def test_new_window_splits_inside_kitty_without_a_subprocess(self) -> None:
        ctx, a, state = self._one_window_context()
        boss = FakeBoss(FakeKitty(state), window_ids=(5,))
        with mock.patch.object(kr.subprocess, "run") as sub_run:
            load_kitten("new_window.py")["handle_result"](["new_window.py", "vsplit"], None, 5, boss)
        sub_run.assert_not_called()
        self.assertEqual(boss.errors, [])
        launch = [c for c in boss.fake.calls if c[0] == "launch"][0]
        self.assertEqual(launch[1], "--type=window")
        self.assertEqual(launch[launch.index("--match") + 1], "window_id:5")
        self.assertEqual(launch[launch.index("--location") + 1], "vsplit")
        self.assertEqual(len(storage.load(ctx.id).tabs[0].windows), 2)
        self.assertIsNone(kr._inside)

    def test_a_failure_is_shown_in_kitty_and_does_not_escape(self) -> None:
        # kitty raises SystemExit for a command line it cannot parse.
        for failure in (ValueError("boom"), SystemExit("boom")):
            with self.subTest(failure=type(failure).__name__):
                boss = FakeBoss(FakeKitty([]), window_ids=(5,))
                boss.call_remote_control = mock.Mock(side_effect=failure)
                with mock.patch.object(sys, "stderr", new_callable=io.StringIO) as err:
                    load_kitten("new_window.py")["handle_result"](["new_window.py"], None, 5, boss)
                self.assertEqual(len(boss.errors), 1)
                self.assertEqual(boss.errors[0][0], "New context window")
                self.assertIn("boom", boss.errors[0][1])
                self.assertFalse(boss.shown_while_handling_an_exception)
                self.assertIn("New context window", err.getvalue())  # also on kitty's stderr
                self.assertIsNone(kr._inside)

    def test_zmx_that_cannot_be_started_does_not_stop_the_window_closing(self) -> None:
        ctx, a, state = self._one_window_context()
        boss = FakeBoss(FakeKitty(state), window_ids=(5,))
        with mock.patch.object(actions.subprocess, "run", side_effect=FileNotFoundError("zmx")):
            load_kitten("window_kill.py")["handle_result"](["window_kill.py"], None, 5, boss)
        self.assertIn(["close-window", "--match", "id:5"], boss.fake.calls)
        self.assertEqual(boss.errors, [])

    def test_no_window_means_nothing_happens(self) -> None:
        boss = FakeBoss(FakeKitty([]))
        for name in ("new_window.py", "window_kill.py", "close_context_window.py"):
            load_kitten(name)["handle_result"]([name], None, 0, boss)
        self.assertEqual((boss.fake.calls, boss.errors), ([], []))

    def test_window_kill_ends_the_session_and_closes_the_window(self) -> None:
        ctx, a, state = self._one_window_context()
        boss = FakeBoss(FakeKitty(state), window_ids=(5,))
        with mock.patch.object(actions.subprocess, "run") as zmx:
            load_kitten("window_kill.py")["handle_result"](["window_kill.py"], None, 5, boss)
        self.assertEqual(zmx.call_args[0][0][1:], ["kill", a.id])
        self.assertIn(["close-window", "--match", "id:5"], boss.fake.calls)
        self.assertEqual(storage.load(ctx.id).tabs, [])
        self.assertEqual(boss.errors, [])

    def test_close_context_window_detaches_and_reports_a_plain_window(self) -> None:
        ctx, a, state = self._one_window_context()
        boss = FakeBoss(FakeKitty(state), window_ids=(5, 6))
        kitten = load_kitten("close_context_window.py")
        kitten["handle_result"](["close_context_window.py"], None, 5, boss)
        self.assertEqual([c for c in boss.fake.calls if c[0] == "close-window"], [["close-window", "--match", "id:5"]])
        self.assertEqual(storage.load(ctx.id).tabs[0].windows[0].state, STATE_DETACHED)
        with mock.patch.object(sys, "stderr", new_callable=io.StringIO):
            kitten["handle_result"](["close_context_window.py"], None, 6, boss)
        self.assertEqual(boss.errors, [("Close context window", "This window is not in a context.")])
        self.assertFalse(boss.shown_while_handling_an_exception)

    def test_new_context_window_launches_the_picker_even_with_no_window(self) -> None:
        for target in (5, 0):
            with self.subTest(target=target):
                boss = FakeBoss(FakeKitty([]), window_ids=(5,))
                load_kitten("new_context_window.py")["handle_result"](["new_context_window.py"], None, target, boss)
                self.assertEqual(boss.errors, [])
                self.assertEqual(boss.fake.calls[0][:3], ["launch", "--type=os-window", "--allow-remote-control"])

    def test_tab_rename_asks_in_the_overlay_and_applies_inside_kitty(self) -> None:
        ctx, a, state = self._one_window_context()
        kitten = load_kitten("context_tab_rename.py")
        with mock.patch("builtins.input", return_value="  backend  "), mock.patch.object(kr, "_run") as run:
            self.assertEqual(kitten["main"](["context_tab_rename.py"]), "backend")
            run.assert_not_called()  # the overlay half never talks to kitty
        boss = FakeBoss(FakeKitty(state), window_ids=(5,))
        kitten["handle_result"](["context_tab_rename.py"], "backend", 5, boss)
        self.assertEqual(storage.load(ctx.id).tabs[0].label, "backend")
        self.assertIn(["set-tab-title", "--match", "window_id:5", "backend"], boss.fake.calls)
        self.assertEqual(boss.errors, [])

    def test_context_rename_applies_the_answer_and_reports_a_plain_window(self) -> None:
        ctx, a, state = self._one_window_context()
        kitten = load_kitten("context_rename.py")
        boss = FakeBoss(FakeKitty(state), window_ids=(5, 6))
        kitten["handle_result"](["context_rename.py"], "billing", 5, boss)
        self.assertEqual(storage.load(ctx.id).label, "billing")
        with mock.patch.object(sys, "stderr", new_callable=io.StringIO):
            kitten["handle_result"](["context_rename.py"], "x", 6, boss)
        self.assertEqual(boss.errors, [("Rename context", "This window is not in a context.")])

    def test_a_blank_or_cancelled_name_changes_nothing(self) -> None:
        ctx, a, state = self._one_window_context()
        for name in ("context_rename.py", "context_tab_rename.py"):
            kitten = load_kitten(name)
            with mock.patch("builtins.input", side_effect=EOFError):
                self.assertEqual(kitten["main"]([name]), "")
            boss = FakeBoss(FakeKitty(state), window_ids=(5,))
            kitten["handle_result"]([name], "", 5, boss)
            self.assertEqual((boss.fake.calls, boss.errors), ([], []))
        self.assertEqual((storage.load(ctx.id).label, storage.load(ctx.id).tabs[0].label), ("api", "editor"))


class RemoteControlConfigTests(unittest.TestCase):
    """allow_remote_control is off, so every window that runs `kitten @` must be launched with a grant."""

    DRIVERS = ("context_picker.py", "context_selftest.py", "restore_on_launch.py")

    def _launch_lines(self, name: str) -> list[str]:
        lines = (CONFIG_DIR / name).read_text().splitlines()
        return [l for l in lines if not l.lstrip().startswith("#") and any(d in l for d in self.DRIVERS)]

    def test_remote_control_is_off(self) -> None:
        settings = [l.split() for l in (CONFIG_DIR / "kitty.conf").read_text().splitlines() if l.startswith("allow_remote_control")]
        self.assertEqual(settings, [["allow_remote_control", "no"]])

    def test_every_launch_of_a_kitten_at_driver_is_granted_remote_control(self) -> None:
        for name in ("kitty.conf", "contexts/panel-macos.conf", "contexts/startup.session"):
            lines = self._launch_lines(name)
            self.assertTrue(lines, f"{name}: found no launch of a `kitten @` driver")
            for line in lines:
                with self.subTest(file=name, line=line[:60]):
                    words = line.split()
                    self.assertIn("launch", words)
                    # kitty's launch stops reading options at the first word that is not one;
                    # a flag after the program name would be passed to the program instead.
                    options = []
                    for word in words[words.index("launch") + 1:]:
                        if not word.startswith("--"):
                            break
                        options.append(word)
                    self.assertIn("--allow-remote-control", options)
                    # The program: kitty's own Python on one of our files.
                    program = words[words.index("launch") + 1 + len(options):]
                    self.assertEqual(program[:2], ["kitty", "+launch"])
                    self.assertTrue(program[2].endswith(self.DRIVERS), program[2])

    def test_no_launch_line_names_a_user_s_home_directory(self) -> None:
        # The same files serve every machine and every user name. kitty expands ~ in the words
        # of a launch line in kitty.conf. In a session file it expands ~ in --cwd only.
        for name in ("kitty.conf", "contexts/panel-macos.conf", "contexts/startup.session"):
            lines = self._launch_lines(name)
            self.assertTrue(lines)
            for line in lines:
                with self.subTest(file=name, line=line[:60]):
                    self.assertNotRegex(line, r"/Users/|/home/")
                    words = line.split()
                    file = next(w for w in words if w.endswith(self.DRIVERS))
                    if name.endswith(".conf"):
                        self.assertTrue(file.startswith("~/.config/kitty/"), file)
                    else:
                        self.assertIn("--cwd=~/.config/kitty", words[:words.index("kitty")])
                        self.assertNotIn("/", file)


class KeymapConfigTests(unittest.TestCase):
    """The `ctx_*` action aliases in kitty.conf and the keys mapped to them."""

    def setUp(self) -> None:
        lines = [l.split() for l in (CONFIG_DIR / "kitty.conf").read_text().splitlines()]
        self.aliases = {w[1]: w[2:] for w in lines if len(w) > 2 and w[0] == "action_alias"}
        self.ctx_keys = {w[1]: w[2] for w in lines if len(w) == 3 and w[0] == "map" and w[2].startswith("ctx_")}

    def test_the_keys_of_the_picker_commands(self) -> None:
        self.assertEqual(
            self.ctx_keys,
            {"cmd+shift+p": "ctx_menu", "cmd+k": "ctx_open_context", "ctrl+s>w>m": "ctx_open_context", "ctrl+s>w>k": "ctx_kill_context", "ctrl+s>w>h": "ctx_hosts"},
        )

    def test_the_context_list_is_what_its_alias_runs_and_each_key_is_mapped_once(self) -> None:
        open_context = self.aliases["ctx_open_context"]
        self.assertEqual(open_context[open_context.index("--command") + 1], "select")
        words = [line.split() for line in (CONFIG_DIR / "kitty.conf").read_text().splitlines()]
        mapped = [w[1] for w in words if len(w) > 2 and w[0] == "map"]
        for key in ("cmd+k", "cmd+shift+p", "ctrl+s>w>m"):
            self.assertEqual(mapped.count(key), 1, key)

    def test_every_mapped_alias_is_defined(self) -> None:
        for key, alias in self.ctx_keys.items():
            with self.subTest(key=key):
                self.assertIn(alias, self.aliases)

    def test_picker_aliases_name_commands_the_picker_has(self) -> None:
        from contexts import menu

        commands = {a: w[w.index("--command") + 1] for a, w in self.aliases.items() if "--command" in w}
        self.assertEqual(commands["ctx_kill_context"], "kill_context")
        for alias, command in commands.items():
            with self.subTest(alias=alias):
                self.assertIn(command, menu.COMMANDS)
        self.assertNotIn("--command", self.aliases["ctx_menu"])  # no command: the picker shows its base menu


class PanelTests(unittest.TestCase):
    """contexts/panel-macos.conf: the picker in a floating panel."""

    def aliases(self, name: str) -> dict[str, list[str]]:
        lines = [l.split() for l in (CONFIG_DIR / name).read_text().splitlines()]
        return {w[1]: w[2:] for w in lines if w and w[0] == "action_alias"}

    def test_the_panel_runs_what_the_tab_runs(self) -> None:
        panel, tab = self.aliases("contexts/panel-macos.conf"), self.aliases("kitty.conf")
        self.assertEqual(sorted(panel), ["ctx_menu", "ctx_open_context"])
        for alias, words in panel.items():
            with self.subTest(alias=alias):
                self.assertIn("--type=os-panel", words)
                self.assertEqual(words[words.index("kitty"):], tab[alias][tab[alias].index("kitty"):])

    def test_it_is_included_after_every_alias_and_map_it_overrides(self) -> None:
        lines = [l for l in (CONFIG_DIR / "kitty.conf").read_text().splitlines() if l and not l.startswith("#")]
        self.assertEqual(lines[-1], "globinclude contexts/panel-${KITTY_OS}.conf")

    def test_fzf_draws_the_border_in_the_panel_only(self) -> None:
        from contexts import choose as ch

        theme = dict(l.split()[:2] for l in (CONFIG_DIR / "themes" / "cracked.conf").read_text().splitlines() if l[:1].isalpha())
        for alias, words in self.aliases("contexts/panel-macos.conf").items():
            with self.subTest(alias=alias):
                self.assertIn("--env=CTX_PANEL=1", words[:words.index("kitty")])
                # The background is a window's own, and the cursor starts in that color.
                self.assertEqual([w for w in words if w.startswith("--color")], [f"--color=cursor={theme['background'].lower()}"])
        self.assertIn(theme["cursor"].lower(), ch.SHOW_CURSOR)
        with mock.patch.dict(os.environ, {"CTX_PANEL": "1"}):
            self.assertIn("--border=rounded", ch.fzf_args("x> "))
        with mock.patch.dict(os.environ):
            os.environ.pop("CTX_PANEL", None)
            self.assertNotIn("--border=rounded", ch.fzf_args("x> "))

    def test_the_first_list_has_the_cursor_wait_at_its_prompt(self) -> None:
        from contexts import choose as ch

        ended = mock.Mock(returncode=130, stdout="")
        for panel, fzf, want in (("1", "/bin/fzf", "\033[?1049h\033[2;12H" + ch.SHOW_CURSOR), ("1", None, ch.SHOW_CURSOR), ("0", "/bin/fzf", "")):
            with self.subTest(panel=panel, fzf=fzf), mock.patch.dict(os.environ, {"CTX_PANEL": panel}), \
                    mock.patch.object(ch, "_cursor_waits", True), mock.patch.object(ch, "fzf_bin", return_value=fzf), \
                    mock.patch.object(ch.subprocess, "run", return_value=ended), mock.patch("builtins.input", return_value=""), \
                    mock.patch("builtins.print"), mock.patch("sys.stdout", new_callable=io.StringIO) as out:
                ch.choose(["a"], "context> ")
                ch.choose(["a"], "where> ")  # a later one moves the cursor as usual
                self.assertEqual(out.getvalue(), want)

    def test_the_list_stays_until_the_panel_closes_or_a_message_comes(self) -> None:
        from contexts import choose as ch, menu

        for panel in ("1", "0"):
            with self.subTest(panel=panel), mock.patch.dict(os.environ, {"CTX_PANEL": panel}), mock.patch.object(ch, "_cursor_waits", False), \
                    mock.patch("sys.stdout", new_callable=io.StringIO) as out:
                self.assertEqual("--no-clear" in ch.fzf_args("x> "), panel == "1")
                menu.default_ui().say("Failed: no")
                self.assertEqual(out.getvalue(), ("\033[?1049l" if panel == "1" else "") + "Failed: no\n")

    def test_a_question_in_the_panel_is_asked_with_fzf(self) -> None:
        from contexts import choose as ch

        for status, out, want in ((1, "api \n", "api"), (1, "\n", ""), (130, "", None), (2, "", None)):
            with self.subTest(status=status, out=out), mock.patch.dict(os.environ, {"CTX_PANEL": "1"}), \
                    mock.patch.object(ch, "fzf_bin", return_value="/bin/fzf"), mock.patch.object(ch, "first_cursor"), \
                    mock.patch.object(ch.subprocess, "run", return_value=mock.Mock(returncode=status, stdout=out)) as run:
                self.assertEqual(ch.ask("Context name: "), want)
                self.assertIn("Context name: ", run.call_args[0][0])
        with mock.patch.dict(os.environ, {"CTX_PANEL": "1"}), mock.patch.object(ch, "fzf_bin", return_value=None), \
                mock.patch.object(ch, "first_cursor"), mock.patch("builtins.input", return_value=" api "):
            self.assertEqual(ch.ask("Context name: "), "api")

    def test_fzf_has_the_colors_it_has_in_the_shell(self) -> None:
        zshrc = CONFIG_DIR.parents[2] / "zsh/.zshrc"
        if not zshrc.exists():
            self.skipTest("no .zshrc beside this configuration")
        block = zshrc.read_text().split("local -a c=(", 1)[1].split("\n  )", 1)[0]
        want = "env FZF_DEFAULT_OPTS=--color=" + ",".join(shlex.split(block))
        self.assertIn(want, (CONFIG_DIR / "themes" / "cracked.conf").read_text().splitlines())

    def test_the_watcher_hides_the_tab_bar_once(self) -> None:
        watcher = runpy.run_path(str(CONFIG_DIR / "contexts" / "panel_watcher.py"))
        tabs = mock.Mock(tab_bar_hidden=False)
        boss, window = mock.Mock(os_window_map={3: tabs}), mock.Mock(os_window_id=3)
        tabs.resize.side_effect = lambda **_: watcher["on_resize"](boss, window, {})  # as kitty does
        watcher["on_resize"](boss, window, {})
        self.assertTrue(tabs.tab_bar_hidden)
        self.assertEqual(tabs.tab_bar.blank_rects, ())
        tabs.mark_tab_bar_dirty.assert_called_once_with()
        tabs.resize.assert_called_once_with(only_tabs=True)
        self.assertEqual((window.screen.cursor.x, window.screen.cursor.y), (11, 1))  # as choose.first_cursor has it


class DamagedOpenListTests(_StoreTest):
    """`_open.json` only feeds startup restore. A damaged copy must not break opening or killing."""

    def setUp(self) -> None:
        super().setUp()
        with open(os.path.join(self._tmp.name, storage.OPEN_FILE), "w") as f:
            f.write("{ truncated")

    def test_kill_context_still_ends_sessions_and_closes_windows(self) -> None:
        ctx = ops.new_context("gone")
        a = ops.add_window(ctx, "a", None)
        storage.save(ctx)
        state = [{"id": 1, "tabs": [{"id": 2, "windows": [
            {"id": 5, "user_vars": {"kitty_context": ctx.id, "kitty_window": a.id}}]}]}]
        fake = FakeKitty(state)
        with mock.patch.object(kr, "_run", side_effect=fake), mock.patch.object(actions.subprocess, "run") as zmx:
            self.assertEqual(actions.kill_context(ctx.id, anchor=None), 1)
        self.assertEqual(zmx.call_args[0][0][1:], ["kill", a.id])
        self.assertIn(["close-window", "--match", "id:5"], fake.calls)
        self.assertIsNone(storage.load(ctx.id))

    def test_open_context_completes_and_rewrites_the_list(self) -> None:
        ctx = ops.new_context("api")
        ops.add_window(ctx, "a", None)
        storage.save(ctx)
        with mock.patch.object(kr, "_run", side_effect=FakeKitty([])):
            self.assertEqual(kr.open_context(ctx, anchor=None, new_os_window=True), "opened")
        self.assertEqual(storage.load_open_ids(), [ctx.id])


class WindowProgramTests(_StoreTest):
    """The files kitty runs in a window with `kitty +launch <file>`: the picker and startup restore."""

    def test_restore_reports_a_damaged_context_and_restores_the_rest(self) -> None:
        good = ops.new_context("good")
        ops.add_window(good, "w", None)
        storage.save(good)
        with open(os.path.join(self._tmp.name, "ctx-deadbeef.json"), "w") as f:
            f.write("{ truncated")
        storage.add_open_id("ctx-deadbeef")  # the damaged one comes first
        storage.add_open_id(good.id)
        fake = FakeKitty([])
        with mock.patch.object(kr, "_run", side_effect=fake), mock.patch("builtins.input", return_value=""), \
                mock.patch("builtins.print") as out:
            load_kitten("restore_on_launch.py")["main"]([])
        self.assertEqual([c[1] for c in fake.calls if c[0] == "launch"], ["--type=os-window"])
        printed = " ".join(str(c[0][0]) for c in out.call_args_list if c[0])
        self.assertIn("ctx-deadbeef.json", printed)

    def test_picker_reads_its_arguments_when_run_as_a_program(self) -> None:
        # `kitty +launch file args...` runs the file as __main__ with sys.argv = [file, args...].
        path = str(CONFIG_DIR / "context_picker.py")
        asked: list[str] = []

        def answer(prompt: str = "") -> str:
            asked.append(prompt)
            return ""

        with mock.patch.object(sys, "argv", [path, "--command", "rename_tab", "--anchor", "5"]), \
                mock.patch.object(sys, "path", list(sys.path)), mock.patch("builtins.input", side_effect=answer):
            runpy.run_path(path, run_name="__main__")
        self.assertEqual(asked, ["Tab name: "])  # the named command ran, and a blank name changes nothing


class RenameTabTests(_StoreTest):
    def test_rename_tab_saves_label_and_sets_kitty_title(self) -> None:
        ctx = ops.new_context("api")
        a = ops.add_window(ctx, "editor", None)
        storage.save(ctx)
        state = [{"id": 1, "tabs": [{"id": 2, "title": "shell", "windows": [
            {"id": 5, "user_vars": {"kitty_context": ctx.id, "kitty_window": a.id}}]}]}]
        fake = FakeKitty(state)
        with mock.patch.object(kr, "_run", side_effect=fake):
            self.assertEqual(actions.rename_tab(5, "backend"), "backend")
        self.assertEqual(storage.load(ctx.id).tabs[0].label, "backend")
        self.assertIn(["set-tab-title", "--match", "window_id:5", "backend"], fake.calls)

    def test_rename_tab_refuses_a_window_outside_a_context(self) -> None:
        with mock.patch.object(kr, "_run", side_effect=FakeKitty([{"id": 1, "tabs": [{"id": 2, "windows": [{"id": 9, "user_vars": {}}]}]}])):
            with self.assertRaises(ValueError):
                actions.rename_tab(9, "x")

    def test_rename_tab_separates_leading_hyphen_title_from_flags(self) -> None:
        ctx = ops.new_context("api")
        a = ops.add_window(ctx, "editor", None)
        storage.save(ctx)
        state = [{"id": 1, "tabs": [{"id": 2, "title": "shell", "windows": [
            {"id": 5, "user_vars": {"kitty_context": ctx.id, "kitty_window": a.id}}]}]}]
        for title in ("-foo", "-", "--help"):
            with self.subTest(title=title):
                fake = FakeKitty(state)
                with mock.patch.object(kr, "_run", side_effect=fake):
                    self.assertEqual(actions.rename_tab(5, title), title)
                self.assertEqual(storage.load(ctx.id).tabs[0].label, title)
                set_calls = [c for c in fake.calls if c[0] == "set-tab-title"]
                self.assertEqual(len(set_calls), 1)
                self.assertEqual(
                    set_calls[0],
                    ["set-tab-title", "--match", "window_id:5", "--", title],
                    "L-008: set-tab-title argv missing -- before title",
                )


class ScriptedUI:
    """A menu UI that answers from scripted lists, so the menu can be tested without a terminal."""

    def __init__(self, picks=(), asks=(), confirms=()):
        self.picks = list(picks)  # each: (key, index) or None
        self.asks = list(asks)
        self.confirms = list(confirms)
        self.said: list[str] = []
        self.asked: list[str] = []  # the questions put with ask and confirm
        self.prompts: list[str] = []
        self.items: list[list[str]] = []  # what each list showed
        self.headers: list[str | None] = []  # the notice above each list

    def choose(self, items, prompt, expect=(), header=None, more=()):
        self.prompts.append(prompt)
        self.items.append([*items, *more])
        self.headers.append(header)
        return self.picks.pop(0)

    def ask(self, prompt):
        self.asked.append(prompt)
        return self.asks.pop(0)

    def confirm(self, prompt):
        self.asked.append(prompt)
        return self.confirms.pop(0)

    def say(self, message):
        self.said.append(message)

    def as_ui(self):
        from contexts.menu import UI

        return UI(choose=self.choose, ask=self.ask, confirm=self.confirm, say=self.say)


class MenuTests(_StoreTest):
    def _ctx(self, anchor=5, self_id=8):
        from contexts.menu import Caller

        return Caller(anchor=anchor, self_id=self_id)

    def test_select_opens_the_chosen_context_and_closes_the_picker(self) -> None:
        from contexts import menu

        a = ops.new_context("alpha")
        storage.save(a)
        ui = ScriptedUI(picks=[(None, 2)])  # the first context, after New context and Add remote host
        with mock.patch.object(menu.kr, "open_context", return_value="opened") as opn:
            self.assertTrue(menu.run("select", self._ctx(), ui.as_ui()))
        ctx_arg, anchor = opn.call_args[0][0], opn.call_args[0][1]
        self.assertEqual(ctx_arg.id, a.id)
        self.assertEqual(anchor, 5)
        self.assertEqual(opn.call_args[1], {"close_window": 8})

    def test_select_new_context_asks_for_a_name(self) -> None:
        from contexts import menu

        ui = ScriptedUI(picks=[(None, 0)], asks=["api"])
        with mock.patch.object(menu.kr, "open_context", return_value="opened"):
            self.assertTrue(menu.run("select", self._ctx(), ui.as_ui()))
        self.assertEqual([w.label for w in storage.list_all()], ["api"])

    def test_new_context_blank_name_gets_a_default(self) -> None:
        from contexts import menu

        ui = ScriptedUI(asks=[""])
        with mock.patch.object(menu.kr, "open_context", return_value="opened"):
            menu.run("new_context", self._ctx(), ui.as_ui())
        self.assertTrue(storage.list_all()[0].label.startswith("context "))

    def _damage(self, name: str = "ctx-deadbeef.json") -> None:
        with open(os.path.join(self._tmp.name, name), "w") as f:
            f.write("{ truncated")

    def test_one_damaged_file_does_not_disable_the_picker(self) -> None:
        from contexts import menu

        a = ops.new_context("alpha")
        storage.save(a)
        self._damage()
        ui = ScriptedUI(picks=[(None, 2)])  # after New context and Add remote host
        with mock.patch.object(menu.kr, "open_context", return_value="opened") as opn:
            self.assertTrue(menu.run("select", self._ctx(), ui.as_ui()))
        self.assertEqual(opn.call_args[0][0].id, a.id)
        self.assertEqual(len(ui.items[0]), 3)  # New context, Add remote host, alpha; the damaged file is not an entry
        self.assertTrue(ui.headers[0].startswith("skipped ctx-deadbeef.json: "))

        kill_ui = ScriptedUI(picks=[(None, 0)], confirms=[False])
        self.assertTrue(menu.run("kill_context", self._ctx(), kill_ui.as_ui()))
        self.assertTrue(kill_ui.headers[0].startswith("skipped ctx-deadbeef.json: "))

    def test_detached_list_names_a_damaged_file(self) -> None:
        from contexts import menu

        ctx = ops.new_context("alpha")
        ops.add_window(ctx, "w", None)
        storage.save(ctx)
        self._damage()
        ui = ScriptedUI(picks=[None])
        with mock.patch.object(menu.kr, "ls", return_value=[]):
            self.assertTrue(menu.run("detached", self._ctx(), ui.as_ui()))
        self.assertEqual(len(ui.items[0]), 1)
        self.assertTrue(ui.headers[0].startswith("skipped ctx-deadbeef.json: "))

        storage.delete(ctx.id)  # nothing readable is left: a failure, so the message stays on screen
        ui = ScriptedUI()
        with mock.patch.object(menu.kr, "ls", return_value=[]):
            self.assertFalse(menu.run("detached", self._ctx(), ui.as_ui()))
        self.assertIn("skipped ctx-deadbeef.json: ", ui.said[0])

    def test_no_notice_when_every_file_is_readable(self) -> None:
        from contexts import menu

        storage.save(ops.new_context("alpha"))
        ui = ScriptedUI(picks=[None])
        menu.run("select", self._ctx(), ui.as_ui())
        self.assertEqual(ui.headers, [None])

    def test_only_damaged_files_is_a_failure_that_names_them(self) -> None:
        from contexts import menu

        self._damage()
        ui = ScriptedUI()
        # False keeps the picker's tab open ("Press Enter to close"); True would close it unread.
        self.assertFalse(menu.run("kill_context", self._ctx(), ui.as_ui()))
        self.assertEqual(len(ui.said), 1)
        self.assertIn("no readable contexts", ui.said[0])
        self.assertIn("skipped ctx-deadbeef.json: ", ui.said[0])

    def test_an_empty_store_is_not_a_failure(self) -> None:
        from contexts import menu

        ui = ScriptedUI()
        self.assertTrue(menu.run("kill_context", self._ctx(), ui.as_ui()))
        self.assertEqual(ui.said, ["No contexts yet."])

    def test_new_context_still_works_beside_a_damaged_file(self) -> None:
        from contexts import menu

        self._damage()
        ui = ScriptedUI(asks=[""])
        with mock.patch.object(menu.kr, "open_context", return_value="opened"):
            self.assertTrue(menu.run("new_context", self._ctx(), ui.as_ui()))
        self.assertEqual([w.label for w in storage.list_all()], ["context 1"])

    def test_kill_context_only_when_confirmed(self) -> None:
        from contexts import menu

        ctx = ops.new_context("gone")
        storage.save(ctx)
        with mock.patch.object(menu.actions, "kill_context") as kill:
            menu.run("kill_context", self._ctx(), ScriptedUI(picks=[(None, 0)], confirms=[False]).as_ui())
            kill.assert_not_called()
            menu.run("kill_context", self._ctx(), ScriptedUI(picks=[(None, 0)], confirms=[True]).as_ui())
            kill.assert_called_once_with(ctx.id, 5, hosts.LOCAL)

    def test_detached_enter_reattaches_an_open_contexts_window(self) -> None:
        from contexts import menu

        item = {"ctx_id": "ctx-00000001", "ctx_label": "api", "ctx_open": True, "tab_label": "t", "win_id": "win-00000001", "win_label": "w", "cwd": None}
        ui = ScriptedUI(picks=[(None, 0)])
        with mock.patch.object(menu.actions, "detached_windows", return_value=[item]), \
                mock.patch.object(menu.kr, "ls", return_value=[]), \
                mock.patch.object(menu.kr, "reattach_window") as re_:
            menu.run("detached", self._ctx(), ui.as_ui())
        re_.assert_called_once_with("ctx-00000001", "win-00000001", hosts.LOCAL)

    def test_detached_enter_on_a_closed_context_explains_instead(self) -> None:
        from contexts import menu

        item = {"ctx_id": "ctx-00000001", "ctx_label": "api", "ctx_open": False, "tab_label": "t", "win_id": "win-00000001", "win_label": "w", "cwd": None}
        ui = ScriptedUI(picks=[(None, 0)])
        with mock.patch.object(menu.actions, "detached_windows", return_value=[item]), \
                mock.patch.object(menu.kr, "ls", return_value=[]), \
                mock.patch.object(menu.kr, "reattach_window") as re_:
            menu.run("detached", self._ctx(), ui.as_ui())
        re_.assert_not_called()
        self.assertTrue(any("isn't open" in m for m in ui.said))

    def test_detached_f3_prunes_all_after_confirming(self) -> None:
        from contexts import menu

        items = [
            {"ctx_id": "ctx-00000001", "ctx_label": "a", "ctx_open": True, "tab_label": "t", "win_id": "win-00000001", "win_label": "w", "cwd": None},
            {"ctx_id": "ctx-00000001", "ctx_label": "a", "ctx_open": True, "tab_label": "t", "win_id": "win-00000002", "win_label": "w", "cwd": None},
        ]
        ui = ScriptedUI(picks=[("f3", 0)], confirms=[True])
        with mock.patch.object(menu.actions, "detached_windows", return_value=items), \
                mock.patch.object(menu.kr, "ls", return_value=[]), \
                mock.patch.object(menu.actions, "prune_window") as prune:
            menu.run("detached", self._ctx(), ui.as_ui())
        self.assertEqual(
            [c[0] for c in prune.call_args_list],
            [("ctx-00000001", "win-00000001", hosts.LOCAL), ("ctx-00000001", "win-00000002", hosts.LOCAL)],
        )

    def test_base_menu_runs_the_chosen_command(self) -> None:
        from contexts import menu

        ui = ScriptedUI(picks=[(None, menu.BASE_MENU.index("new_tab"))])
        with mock.patch.object(menu.actions, "new_window") as nw:
            self.assertTrue(menu.run(None, self._ctx(), ui.as_ui()))
        nw.assert_called_once_with(5, where="tab")

    def test_anchor_commands_fail_cleanly_without_an_anchor(self) -> None:
        from contexts import menu

        ui = ScriptedUI()
        self.assertFalse(menu.run("kill_window", self._ctx(anchor=None), ui.as_ui()))
        self.assertTrue(any(m.startswith("Failed") for m in ui.said))

    def test_unknown_command_is_reported(self) -> None:
        from contexts import menu

        ui = ScriptedUI()
        self.assertFalse(menu.run("nope", self._ctx(), ui.as_ui()))
        self.assertTrue(any("Unknown command" in m for m in ui.said))


# ---- the host layer (hosts.py) ---------------------------------------------------------------

import fnmatch  # noqa: E402

from contexts import hosts  # noqa: E402


REPO_CONFIG_FILE = hosts.CONFIG_FILE  # the user's own settings; the tests below never read them


def setUpModule() -> None:
    """Give every test a config.json of its own that names a stand-in for zmx.

    The user's config.json may name the real zmx, and PATH may hold none at all. No test
    runs zmx; the stand-in only has to be a program, so that its path can be looked up.
    """
    made = tempfile.TemporaryDirectory()
    unittest.addModuleCleanup(made.cleanup)
    stand_in = pathlib.Path(made.name) / "zmx"
    stand_in.write_text("#!/bin/sh\nexit 0\n")
    stand_in.chmod(0o755)
    config = pathlib.Path(made.name) / "config.json"
    config.write_text(json.dumps({"zmxPath": {"default": str(stand_in)}}))
    patched = mock.patch.object(hosts, "CONFIG_FILE", config)
    patched.start()
    unittest.addModuleCleanup(patched.stop)


class MemoryHost:
    """A Host that keeps its files in a dict: stands in for a machine that is not this one."""

    def __init__(self) -> None:
        self.files: dict[str, str] = {}

    def names(self, pattern: str) -> list[str]:
        return sorted(n for n in self.files if fnmatch.fnmatchcase(n, pattern))

    def read_many(self, pattern: str) -> list[tuple[str, str]]:
        return [(n, self.files[n]) for n in self.names(pattern)]

    def read(self, name: str) -> str:
        if name not in self.files:
            raise FileNotFoundError(name)
        return self.files[name]

    def write(self, name: str, text: str) -> None:
        self.files[name] = text

    def delete(self, name: str) -> bool:
        return self.files.pop(name, None) is not None

    def zmx_argv(self, *args: str) -> list[str]:
        return ["ssh", "build", "zmx", *args]

    def exclusive(self):
        import contextlib

        return contextlib.nullcontext()


class LocalHostTests(_StoreTest):
    """hosts.LOCAL: the store directory on the machine kitty runs on."""

    def test_names_match_the_pattern_and_come_back_sorted(self) -> None:
        for name in ("ctx-b.json", "_open.json", "ctx-a.json", "ctx-c.json.tmp", "notes.txt"):
            hosts.LOCAL.write(name, "x")
        self.assertEqual(hosts.LOCAL.names("ctx-*.json"), ["ctx-a.json", "ctx-b.json"])
        unsorted = [pathlib.Path(self._tmp.name) / n for n in ("ctx-b.json", "ctx-a.json")]
        with mock.patch.object(hosts.Path, "glob", return_value=iter(unsorted)):
            self.assertEqual(hosts.LOCAL.names("ctx-*.json"), ["ctx-a.json", "ctx-b.json"])

    def test_names_are_empty_when_the_directory_does_not_exist(self) -> None:
        missing = os.path.join(self._tmp.name, "nope")
        with mock.patch.dict(os.environ, {"KITTY_CONTEXTS_DIR": missing}):
            self.assertEqual(hosts.LOCAL.names("ctx-*.json"), [])
        self.assertFalse(os.path.exists(missing))  # listing creates nothing

    def test_a_missing_directory_is_not_even_listed(self) -> None:
        # What Path.glob does with a missing directory differs between Python versions.
        missing = os.path.join(self._tmp.name, "nope")
        with mock.patch.dict(os.environ, {"KITTY_CONTEXTS_DIR": missing}), \
                mock.patch.object(hosts.Path, "glob", side_effect=FileNotFoundError(missing)):
            self.assertEqual(hosts.LOCAL.names("ctx-*.json"), [])

    def test_read_of_a_missing_file_is_file_not_found(self) -> None:
        with self.assertRaises(FileNotFoundError):
            hosts.LOCAL.read("ctx-00000001.json")

    def test_write_creates_the_directory_and_leaves_only_the_file(self) -> None:
        d = os.path.join(self._tmp.name, "new", "store")
        with mock.patch.dict(os.environ, {"KITTY_CONTEXTS_DIR": d}):
            hosts.LOCAL.write("a.json", "text\n")
            self.assertEqual(hosts.LOCAL.read("a.json"), "text\n")
        self.assertEqual(os.listdir(d), ["a.json"])

    def test_a_failed_write_keeps_the_old_text(self) -> None:
        hosts.LOCAL.write("a.json", "old")
        with mock.patch.object(hosts.os, "replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                hosts.LOCAL.write("a.json", "new")
        self.assertEqual(hosts.LOCAL.read("a.json"), "old")
        self.assertEqual(os.listdir(self._tmp.name), ["a.json"])  # failed write cleans up its temp file

    def test_local_read_and_write_use_utf8_under_c_locale(self) -> None:
        script = (
            "import sys; sys.path.insert(0, sys.argv[1])\n"
            "from contexts import hosts\n"
            "hosts.LOCAL.write('u.json', 'caf\\u00e9 \\u2603')\n"
            "assert hosts.LOCAL.read('u.json') == 'caf\\u00e9 \\u2603'\n"
        )
        env = {**os.environ, "LC_ALL": "C", "LANG": "C", "PYTHONUTF8": "0", "KITTY_CONTEXTS_DIR": self._tmp.name}
        done = subprocess.run([sys.executable, "-c", script, str(CONFIG_DIR)], env=env, capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_local_exclusive_serializes_concurrent_mark_closed(self) -> None:
        import threading

        ctx = ops.new_context("api")
        wins = [ops.add_window(ctx, f"w{i}", None) for i in range(4)]
        storage.save(ctx)
        failures: list[BaseException] = []

        def record(win_id: str) -> None:
            try:
                actions.mark_closed(ctx.id, win_id)
            except BaseException as e:  # noqa: BLE001
                failures.append(e)

        threads = [threading.Thread(target=record, args=(w.id,)) for w in wins]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        self.assertEqual(failures, [])
        stored = storage.load(ctx.id)
        self.assertEqual([w.state for t in stored.tabs for w in t.windows], [STATE_DETACHED] * 4)

    def test_kitty_is_never_called_while_the_lock_is_held(self) -> None:
        # kitty's own thread takes this lock when a window closes. An action that holds it and
        # waits for kitty would then wait for ever, and kitty with it.
        import contextlib

        real, held, during = hosts.Local.exclusive, [0], []

        @contextlib.contextmanager
        def noted(host):
            with real(host):
                held[0] += 1
                try:
                    yield
                finally:
                    held[0] -= 1

        ctx = ops.new_context("api")
        a = ops.add_window(ctx, "editor", None)
        b = ops.add_window(ctx, "logs", None, tab_id=ctx.tabs[0].id)
        c = ops.add_window(ctx, "shell", None)
        for win in (b, c):
            win.state = STATE_DETACHED
        storage.save(ctx)
        linked = {"kitty_context": ctx.id, "kitty_window": a.id}
        fake = FakeKitty([{"id": 1, "tabs": [{"id": 2, "windows": [{"id": 5, "user_vars": linked}, {"id": 6, "user_vars": {}}]}]}])

        def run(args):
            if held[0]:
                during.append((action, args[0]))
            return fake(args)

        steps = {
            "tab": lambda: actions.new_window(5, "tab"),
            "split": lambda: actions.new_window(5, "vsplit"),
            "new context": lambda: actions.new_window(6, "tab"),
            "reattach beside": lambda: kr.reattach_window(ctx.id, b.id),
            "reattach as a tab": lambda: kr.reattach_window(ctx.id, c.id),
            "rename tab": lambda: actions.rename_tab(5, "x"),
            "prune": lambda: actions.prune_window(ctx.id, b.id),
            "kill window": lambda: actions.kill_window(5),
            "kill context": lambda: actions.kill_context(ctx.id, 5),
        }
        with mock.patch.object(hosts.Local, "exclusive", noted), mock.patch.object(kr, "_run", side_effect=run):
            for action, step in steps.items():
                before = len(fake.calls)
                step()
                self.assertGreater(len(fake.calls), before, action)
        self.assertEqual(during, [])

    def test_a_window_is_in_the_store_before_kitty_opens_it(self) -> None:
        # Otherwise a window that closes at once is recorded as open after it has gone.
        ctx = ops.new_context("api")
        a = ops.add_window(ctx, "editor", None)
        storage.save(ctx)
        linked = {"kitty_context": ctx.id, "kitty_window": a.id}
        fake, seen = FakeKitty([{"id": 1, "tabs": [{"id": 2, "windows": [{"id": 5, "user_vars": linked}]}]}]), []

        def run(args):
            if args[0] == "launch":
                (new,) = [w.id for t in storage.load(ctx.id).tabs for w in t.windows if w.id != a.id]
                actions.mark_closed(ctx.id, new)  # what the watcher does when it closes at once
                seen.append(new)
            return fake(args)

        with mock.patch.object(kr, "_run", side_effect=run):
            actions.new_window(5, "tab")
        self.assertEqual(ops.find_window(storage.load(ctx.id), seen[0])[1].state, STATE_DETACHED)

    def test_a_window_that_kitty_cannot_open_leaves_no_trace_in_the_store(self) -> None:
        ctx = ops.new_context("api")
        a = ops.add_window(ctx, "editor", None)
        b = ops.add_window(ctx, "logs", None, tab_id=ctx.tabs[0].id)
        b.state = STATE_DETACHED
        storage.save(ctx)
        linked = {"kitty_context": ctx.id, "kitty_window": a.id}
        fake = FakeKitty([{"id": 1, "tabs": [{"id": 2, "windows": [{"id": 5, "user_vars": linked}, {"id": 6, "user_vars": {}}]}]}])

        def run(args):
            if args[0] == "launch":
                raise RuntimeError("kitten @ launch failed: no")
            return fake(args)

        with mock.patch.object(kr, "_run", side_effect=run):
            for step in (lambda: actions.new_window(5, "tab"), lambda: actions.new_window(5, "vsplit"),
                         lambda: actions.new_window(6, "tab"), lambda: kr.reattach_window(ctx.id, b.id)):
                with self.assertRaisesRegex(RuntimeError, "launch failed: no"):
                    step()
        self.assertEqual(storage.list_all(), [ctx])  # nor the context made for the window from 6
        self.assertNotIn(True, [i != ctx.id for i in storage.load_open_ids()])

    def test_the_lock_is_given_up_on_when_another_program_keeps_it(self) -> None:
        ctx = ops.new_context("api")
        a = ops.add_window(ctx, "editor", None)
        storage.save(ctx)
        with mock.patch.object(hosts, "LOCAL_LOCK_TIMEOUT", 0.1), hosts.LOCAL.exclusive():
            started = time.monotonic()
            with self.assertRaisesRegex(hosts.HostError, "in use by another program"):
                actions.mark_closed(ctx.id, a.id)
            self.assertLess(time.monotonic() - started, 2)
        self.assertTrue(actions.mark_closed(ctx.id, a.id))  # free again

    def test_delete_says_whether_the_file_was_there(self) -> None:
        hosts.LOCAL.write("a.json", "x")
        self.assertTrue(hosts.LOCAL.delete("a.json"))
        self.assertFalse(hosts.LOCAL.delete("a.json"))
        self.assertEqual(os.listdir(self._tmp.name), [])

    def test_the_store_directory_is_read_from_the_environment_on_every_call(self) -> None:
        hosts.LOCAL.write("a.json", "x")
        with mock.patch.dict(os.environ, {"KITTY_CONTEXTS_DIR": os.path.join(self._tmp.name, "other")}):
            self.assertEqual(hosts.LOCAL.names("*.json"), [])
        self.assertEqual(hosts.LOCAL.names("*.json"), ["a.json"])

    def test_without_a_config_file_zmx_comes_from_path_and_from_nowhere_else(self) -> None:
        with mock.patch.object(hosts, "CONFIG_FILE", pathlib.Path(self._tmp.name) / "absent.json"):
            with mock.patch.object(hosts.shutil, "which", return_value="/somewhere/zmx") as which:
                self.assertEqual(hosts.LOCAL.zmx_argv("attach", "win-11111111"), ["/somewhere/zmx", "attach", "win-11111111"])
            self.assertEqual(which.call_args_list, [mock.call("zmx")])
            with mock.patch.object(hosts.shutil, "which", return_value=None):
                with self.assertRaises(hosts.HostError) as raised:
                    hosts.LOCAL.zmx_argv("list")
        self.assertIn("zmx is not on PATH", str(raised.exception))
        self.assertIn("absent.json", str(raised.exception))  # where to name it instead


class ShellLeftTests(_StoreTest):
    """A window whose shell was left (`exit`, ctrl+d) is removed. One that was lost any other way is kept."""

    WORD = b"\x1b]1337;SetUserVar=kitty_exited=d2luLTExMTExMTEx\x07"  # base64 of win-11111111

    def said(self, shell: str, least: int = 0, terminal: bool = True) -> tuple[bytes, int]:
        """What the session's line of sh prints, and its status, when the login shell is this script."""
        program = pathlib.Path(self._tmp.name) / "shell"
        program.write_text(f"#!/bin/sh\n{shell}\n")
        program.chmod(0o755)
        with mock.patch.object(hosts, "SHELL_LEFT_SECONDS", least):
            argv = hosts.session_command("win-11111111")
        ours, theirs = os.openpty() if terminal else os.pipe()
        try:
            done = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=theirs, env={**os.environ, "SHELL": str(program)}, timeout=30)
            os.write(theirs, b".")  # marks the end; a read may return less than all of it
            printed = b""
            while not printed.endswith(b"."):
                printed += os.read(ours, 4096)
            return printed[:-1], done.returncode
        finally:
            os.close(ours)
            os.close(theirs)

    def test_a_shell_that_ends_by_itself_says_so_with_any_status(self) -> None:
        for status in (0, 1, 3, 130):
            with self.subTest(status=status):
                self.assertEqual(self.said(f"exit {status}"), (self.WORD, status))

    def test_the_shell_is_a_login_shell(self) -> None:
        self.assertEqual(self.said('[ "$*" = -l ] || exit 9')[1], 0)

    def test_a_shell_that_was_killed_or_lasted_no_time_says_nothing(self) -> None:
        for signal_name, status in (("KILL", 137), ("TERM", 143)):
            with self.subTest(signal=signal_name):
                self.assertEqual(self.said(f"kill -{signal_name} $$"), (b"", status))
        self.assertEqual(self.said("exit 129"), (b"", 129))  # SIGHUP; whoever runs the tests may ignore the signal itself
        self.assertEqual(self.said("exit 1", least=5), (b"", 1))

    def test_nothing_is_said_when_the_terminal_has_gone(self) -> None:
        self.assertEqual(self.said("exit 0", terminal=False), (b"", 0))

    def test_the_watcher_removes_a_window_that_was_left_and_keeps_the_others(self) -> None:
        watcher = load_kitten("context_watcher.py")
        ctx = ops.new_context("api")
        a, b, c = (ops.add_window(ctx, name, None) for name in "abc")
        storage.save(ctx)
        # c carries the word of another window: a program in it printed that. It is not believed.
        for win, extra in ((a, {"kitty_exited": a.id}), (b, {}), (c, {"kitty_exited": a.id})):
            linked = {"kitty_context": ctx.id, "kitty_window": win.id, **extra}
            watcher["on_close"](None, types.SimpleNamespace(user_vars=linked), {})
        self.assertEqual([(w.id, w.state) for t in storage.load(ctx.id).tabs for w in t.windows], [(b.id, STATE_DETACHED), (c.id, STATE_DETACHED)])

    def test_leaving_the_last_shell_keeps_the_empty_context(self) -> None:
        ctx = ops.new_context("api")
        a = ops.add_window(ctx, "a", None)
        storage.save(ctx)
        self.assertTrue(actions.mark_closed(ctx.id, a.id, exited=True))
        self.assertEqual(storage.load(ctx.id).tabs, [])
        self.assertFalse(actions.mark_closed(ctx.id, a.id, exited=True))


class OldStoreTests(unittest.TestCase):
    """Contexts were called workspaces: the first use of a store copies the old files, here and on a host."""

    def setUp(self) -> None:
        made = tempfile.TemporaryDirectory()
        self.addCleanup(made.cleanup)
        self.home = pathlib.Path(made.name)
        env = mock.patch.dict(os.environ, {"HOME": made.name})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("KITTY_CONTEXTS_DIR", None)
        self.old, self.new = (self.home / ".local/share" / n for n in ("kitty-workspaces", "kitty-contexts"))
        self.old.mkdir(parents=True)
        self.text = json.dumps({"version": 1, "id": "ws-0000000a", "label": "ws-caf\u00e9", "tabs": [
            {"id": "tab-0000000a", "label": "ws-x", "windows": [{"id": "win-0000000a", "label": "a", "cwd": "/src/ws-1", "state": "open"}]},
        ]}, indent=2, ensure_ascii=False)
        (self.old / "ws-0000000a.json").write_text(self.text, encoding="utf-8")
        (self.old / "ws-0000000b.json").write_bytes(b"{ \xff truncated")
        (self.old / "_open.json").write_text('[\n  "ws-0000000a"\n]\n')
        (self.old / "hosts.json").write_text('{"version": 1, "hosts": {"box": "me@ws-1.example"}}')
        self.before = self.files(self.old)

    def files(self, d: pathlib.Path) -> dict[str, bytes]:
        return {p.name: p.read_bytes() for p in d.iterdir()}

    def check_copied(self) -> None:
        self.assertEqual(sorted(self.files(self.new)), ["_open.json", "ctx-0000000a.json", "ctx-0000000b.json", "hosts.json"])
        self.assertEqual(json.loads((self.new / "ctx-0000000a.json").read_text(encoding="utf-8")), {**json.loads(self.text), "id": "ctx-0000000a"})
        self.assertEqual(self.files(self.old), self.before)
        self.assertEqual(sorted(p.name for p in self.new.parent.glob("kitty-*")), ["kitty-contexts", "kitty-workspaces"])

    def test_on_this_machine(self) -> None:
        found, problems = storage.scan()
        self.assertEqual([(c.id, c.label, c.tabs[0].windows[0].cwd) for c in found], [("ctx-0000000a", "ws-caf\u00e9", "/src/ws-1")])
        self.assertEqual(len(problems), 1)  # the damaged one is still named
        self.assertEqual((storage.load_open_ids(), hosts.saved()), (["ctx-0000000a"], {"box": "me@ws-1.example"}))
        self.check_copied()

    def test_it_happens_once(self) -> None:
        storage.scan()
        storage.delete("ctx-0000000a")
        self.assertEqual(storage.scan()[0], [])  # what was killed since does not come back

    def test_a_store_that_exists_or_was_chosen_is_left_alone(self) -> None:
        with mock.patch.dict(os.environ, {"KITTY_CONTEXTS_DIR": str(self.home / "chosen")}):
            self.assertEqual(storage.scan(), ([], []))
        self.assertFalse(self.new.exists())
        self.new.mkdir()
        self.assertEqual(storage.scan(), ([], []))

    def test_a_copy_that_fails_is_reported_and_tried_again(self) -> None:
        with mock.patch.object(hosts, "_IMPORT_SCRIPT", "echo no room >&2; exit 1"), self.assertRaisesRegex(hosts.HostError, "no room"):
            storage.scan()
        self.assertEqual(len(storage.scan()[0]), 1)

    def test_on_a_host_whatever_is_asked_of_it_first(self) -> None:
        # Through every login shell, as ssh would run it.
        for shell in ("sh", "bash", "zsh", "fish", "dash"):
            if not shutil.which(shell):
                continue

            def run(host, script, data=None, timeout=0):
                done = subprocess.run([shutil.which(shell), "-c", "sh -c " + shlex.quote(script)], input=data or b"", capture_output=True, timeout=30)
                self.assertEqual((done.returncode, done.stderr), (0, b""))
                return done.stdout

            host = hosts.Ssh("build.example")
            for first in (lambda: storage.scan(host), lambda: host.write("x.json", "x"), lambda: host.delete("x.json")):
                with self.subTest(shell=shell), mock.patch.object(hosts.Ssh, "_run", run):
                    first()
                    host.delete("x.json")
                    self.assertEqual([c.id for c in storage.scan(host)[0]], ["ctx-0000000a"])
                    self.check_copied()
                shutil.rmtree(self.new)


class ZmxSettingTests(_StoreTest):
    """config.json: which zmx program this machine runs."""

    def setUp(self) -> None:
        super().setUp()
        self.dir = pathlib.Path(self._tmp.name)
        self.config = self.dir / "config.json"
        patched = mock.patch.object(hosts, "CONFIG_FILE", self.config)
        patched.start()
        self.addCleanup(patched.stop)
        machine = mock.patch.object(hosts.socket, "gethostname", return_value="build.example.com")
        machine.start()
        self.addCleanup(machine.stop)

    def program(self, name: str) -> str:
        path = self.dir / name
        path.write_text("#!/bin/sh\n")
        path.chmod(0o755)
        return str(path)

    def write(self, config: object) -> None:
        self.config.write_text(config if isinstance(config, str) else json.dumps(config))

    def zmx(self) -> str:
        return hosts.LOCAL.zmx_argv("list")[0]

    def test_the_file_is_beside_the_code(self) -> None:
        self.assertEqual(REPO_CONFIG_FILE, CONFIG_DIR / "contexts" / "config.json")

    def test_the_entry_for_this_machine_wins_over_the_default(self) -> None:
        mine, default, other = self.program("mine"), self.program("default"), self.program("other")
        self.write({"zmxPath": {"default": default, "hosts": {"build.example.com": mine, "elsewhere.example.com": other}}})
        self.assertEqual(hosts.LOCAL.zmx_argv("attach", "win-11111111"), [mine, "attach", "win-11111111"])

    def test_a_machine_that_is_not_listed_gets_the_default(self) -> None:
        default, other = self.program("default"), self.program("other")
        self.write({"zmxPath": {"default": default, "hosts": {"elsewhere.example.com": other}}})
        self.assertEqual(self.zmx(), default)
        self.write({"zmxPath": {"default": default}})
        self.assertEqual(self.zmx(), default)

    def test_with_nothing_for_this_machine_zmx_comes_from_path(self) -> None:
        other = self.program("other")
        for config in ({}, {"zmxPath": {}}, {"zmxPath": {"hosts": {}}}, {"zmxPath": {"hosts": {"elsewhere.example.com": other}}}):
            with self.subTest(config=config):
                self.write(config)
                with mock.patch.object(hosts.shutil, "which", return_value="/on/path/zmx") as which:
                    self.assertEqual(self.zmx(), "/on/path/zmx")
                self.assertEqual(which.call_args_list, [mock.call("zmx")])

    def test_a_configured_zmx_is_used_even_when_another_is_on_path(self) -> None:
        mine = self.program("mine")
        self.program("zmx")
        self.write({"zmxPath": {"default": mine}})
        with mock.patch.dict(os.environ, {"PATH": str(self.dir)}):
            self.assertEqual(self.zmx(), mine)

    def test_a_path_may_start_with_a_tilde_and_a_bare_name_is_looked_up_on_path(self) -> None:
        self.program("zmx-here")
        with mock.patch.dict(os.environ, {"HOME": str(self.dir), "PATH": str(self.dir)}):
            self.write({"zmxPath": {"default": "~/zmx-here"}})
            self.assertEqual(self.zmx(), str(self.dir / "zmx-here"))
            self.write({"zmxPath": {"default": "zmx-here"}})
            self.assertEqual(self.zmx(), str(self.dir / "zmx-here"))

    def test_a_configured_zmx_that_is_not_a_program_is_an_error_and_path_is_not_tried(self) -> None:
        self.program("zmx")
        not_executable = self.dir / "plain-file"
        not_executable.write_text("x")
        for path in (str(self.dir / "absent"), str(not_executable), str(self.dir)):
            with self.subTest(path=path):
                self.write({"zmxPath": {"hosts": {"build.example.com": path}}})
                with mock.patch.dict(os.environ, {"PATH": str(self.dir)}):
                    with self.assertRaises(hosts.HostError) as raised:
                        self.zmx()
                self.assertIn(str(self.config), str(raised.exception))
                self.assertIn(path, str(raised.exception))

    def test_a_file_not_in_the_expected_form_is_an_error_that_names_it(self) -> None:
        damaged = (
            "{ truncated", "[]", '"zmx"', '{"zmxpath": {}}', '{"zmxPath": "/bin/zmx"}', '{"zmxPath": {"path": "/bin/zmx"}}',
            '{"zmxPath": {"default": 7}}', '{"zmxPath": {"default": ""}}', '{"zmxPath": {"default": null}}',
            '{"zmxPath": {"hosts": ["/bin/zmx"]}}', '{"zmxPath": {"hosts": {"elsewhere.example.com": 7}}}',
            '{"zmxPath": {"default": "/bin/true"}, "fzfPath": "/bin/fzf"}',
            '{"zmxPath": null}', '{"zmxPath": {"hosts": null}}', '{"zmxPath": {"default": false}}',
        )
        self.program("zmx")
        for text in damaged:
            with self.subTest(text=text):
                self.write(text)
                with mock.patch.dict(os.environ, {"PATH": str(self.dir)}):  # a zmx on PATH is no way out
                    with self.assertRaises(hosts.HostError) as raised:
                        self.zmx()
                self.assertTrue(str(raised.exception).startswith(f"{self.config}: "), str(raised.exception))

    def test_a_file_that_cannot_be_read_is_an_error_that_names_it(self) -> None:
        self.config.mkdir()
        with self.assertRaises(hosts.HostError) as raised:
            self.zmx()
        self.assertTrue(str(raised.exception).startswith(f"{self.config}: IsADirectoryError"))

    def test_a_file_that_is_not_utf_8_is_an_error_that_names_it(self) -> None:
        self.config.write_bytes(b'{"zmxPath": {"default": "\xff"}}')
        with self.assertRaises(hosts.HostError) as raised:
            self.zmx()
        self.assertTrue(str(raised.exception).startswith(f"{self.config}: UnicodeDecodeError"))

    def test_a_relative_path_is_refused_even_when_it_leads_to_a_program_from_here(self) -> None:
        self.program("zmx-here")
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.dir.parent)
        for path in (f"{self.dir.name}/zmx-here", f"./{self.dir.name}/zmx-here"):
            with self.subTest(path=path):
                self.assertTrue(os.access(path, os.X_OK))  # from here it is a program
                self.write({"zmxPath": {"default": path}})
                with self.assertRaises(hosts.HostError) as raised:
                    self.zmx()
                self.assertIn("full path", str(raised.exception))

    def test_the_file_is_found_beside_the_real_code_when_the_code_is_reached_through_a_link(self) -> None:
        # A config directory may link to each file of a dotfiles repository on its own.
        import importlib.util

        link = self.dir / "hosts.py"
        link.symlink_to(CONFIG_DIR / "contexts" / "hosts.py")
        spec = importlib.util.spec_from_file_location("hosts_through_a_link", link)
        module = importlib.util.module_from_spec(spec)
        with mock.patch.object(sys, "dont_write_bytecode", True):
            spec.loader.exec_module(module)
        self.assertEqual(module.CONFIG_FILE, CONFIG_DIR / "contexts" / "config.json")

    def test_opening_a_context_without_zmx_fails_in_the_picker_and_changes_nothing(self) -> None:
        from contexts import menu

        self.write({"zmxPath": {"default": str(self.dir / "absent")}})
        ctx = ops.new_context("api")
        ops.add_window(ctx, "w", None)
        storage.save(ctx)
        # The picker (window 8) was started from window 5, an ordinary window in no context.
        fake = FakeKitty([{"id": 1, "tabs": [{"id": 2, "windows": [{"id": 5, "user_vars": {}}, {"id": 8, "user_vars": {}}]}]}])
        ui = ScriptedUI(picks=[(None, 2)])  # the context, after New context and Add remote host
        with mock.patch.object(kr, "_run", side_effect=fake):
            self.assertFalse(menu.run("select", menu.Caller(anchor=5, self_id=8), ui.as_ui()))
        self.assertIn("is not a program", ui.said[-1])
        self.assertFalse([c for c in fake.calls if c[0] == "close-window"])  # the window the user came from stays
        self.assertFalse([c for c in fake.calls if c[0] == "launch"])
        self.assertEqual(storage.load(ctx.id), ctx)
        self.assertEqual(storage.load_open_ids(), [])

    def test_creating_a_local_context_without_zmx_leaves_no_orphan(self) -> None:
        from contexts import menu

        empty_path = self.dir / "empty-path"
        empty_path.mkdir()
        cases = (
            ("new_context", (), "missing_zmx", {"zmxPath": {"default": str(self.dir / "absent")}}, {}),
            ("new_context", (), "damaged_config", "{ truncated", {}),
            ("new_context", (), "not_on_path", None, {"PATH": str(empty_path)}),
            ("select", ((None, 0),), "select_missing_zmx", {"zmxPath": {"default": str(self.dir / "absent")}}, {}),
        )
        for command, picks, label, config, extra_env in cases:
            with self.subTest(case=label):
                store_dir = self.dir / f"store-{label}"
                if config is None:
                    self.config.unlink(missing_ok=True)
                else:
                    self.write(config)
                fake = FakeKitty(
                    [{"id": 1, "tabs": [{"id": 2, "windows": [{"id": 5, "user_vars": {}}, {"id": 8, "user_vars": {}}]}]}]
                )
                ui = ScriptedUI(picks=picks, asks=["api"])
                env = {"KITTY_CONTEXTS_DIR": str(store_dir), **extra_env}
                with mock.patch.dict(os.environ, env), mock.patch.object(kr, "_run", side_effect=fake):
                    ok = menu.run(command, menu.Caller(anchor=5, self_id=8), ui.as_ui())
                    remaining = storage.list_all()
                    open_ids = storage.load_open_ids()
                self.assertFalse(ok)
                self.assertTrue(ui.said and ui.said[-1].startswith("Failed: "), ui.said)
                self.assertIn(str(self.config), ui.said[-1])
                self.assertEqual(
                    remaining,
                    [],
                    "L-031: new_context left orphan local context file",
                )
                self.assertFalse(store_dir.exists() and list(store_dir.glob("ctx-*.json")))
                self.assertEqual(open_ids, [])
                self.assertFalse([c for c in fake.calls if c[0] == "launch"])
                self.assertFalse([c for c in fake.calls if c[0] == "close-window"])

    def test_the_file_is_read_again_on_every_use(self) -> None:
        first, second = self.program("first"), self.program("second")
        self.write({"zmxPath": {"default": first}})
        self.assertEqual(self.zmx(), first)
        self.write({"zmxPath": {"default": second}})
        self.assertEqual(self.zmx(), second)
        self.config.unlink()
        with mock.patch.object(hosts.shutil, "which", return_value="/on/path/zmx"):
            self.assertEqual(self.zmx(), "/on/path/zmx")

    def test_the_lookup_is_by_the_name_this_machine_gives_itself(self) -> None:
        mine = self.program("mine")
        self.write({"zmxPath": {"hosts": {"laptop.local": mine}}})
        with mock.patch.object(hosts.socket, "gethostname", return_value="laptop.local") as name:
            self.assertEqual(self.zmx(), mine)
        name.assert_called_once_with()
        self.assertEqual(hosts.configured_zmx("laptop.local"), mine)
        self.assertIsNone(hosts.configured_zmx("LAPTOP.local"))  # names are compared as written

    def test_the_config_file_in_the_repository_is_in_the_expected_form(self) -> None:
        if not REPO_CONFIG_FILE.exists():
            self.skipTest("no config.json here")
        with mock.patch.object(hosts, "CONFIG_FILE", REPO_CONFIG_FILE):
            hosts.configured_zmx("build.example.com")  # raises if the file is damaged

    def test_a_new_window_without_zmx_fails_with_the_reason_and_stores_nothing(self) -> None:
        self.write({"zmxPath": {"default": str(self.dir / "absent")}})
        ctx = ops.new_context("api")
        a = ops.add_window(ctx, "w", None)
        storage.save(ctx)
        state = [{"id": 1, "tabs": [{"id": 2, "windows": [
            {"id": 5, "user_vars": {"kitty_context": ctx.id, "kitty_window": a.id}}]}]}]
        boss = FakeBoss(FakeKitty(state), window_ids=(5,))
        with mock.patch.object(sys, "stderr", new_callable=io.StringIO):
            load_kitten("new_window.py")["handle_result"](["new_window.py", "vsplit"], None, 5, boss)
        self.assertEqual(len(boss.errors), 1)
        self.assertIn("is not a program", boss.errors[0][1])
        self.assertFalse([c for c in boss.fake.calls if c[0] == "launch"])
        self.assertEqual(storage.load(ctx.id), ctx)  # the window that could not start was not stored

    def test_killing_a_window_without_zmx_still_closes_it(self) -> None:
        self.write("{ truncated")
        ctx = ops.new_context("api")
        a = ops.add_window(ctx, "w", None)
        storage.save(ctx)
        state = [{"id": 1, "tabs": [{"id": 2, "windows": [
            {"id": 5, "user_vars": {"kitty_context": ctx.id, "kitty_window": a.id}}]}]}]
        boss = FakeBoss(FakeKitty(state), window_ids=(5,))
        with mock.patch.object(actions.subprocess, "run") as run:
            load_kitten("window_kill.py")["handle_result"](["window_kill.py"], None, 5, boss)
        run.assert_not_called()  # there was no zmx to run
        self.assertIn(["close-window", "--match", "id:5"], boss.fake.calls)
        self.assertEqual(boss.errors, [])


class StoreOnAnotherHostTests(_StoreTest):
    """storage.py reaches files only through the host it is given."""

    def test_every_store_function_works_on_the_host_it_is_given(self) -> None:
        host = MemoryHost()
        ctx = ops.new_context("api")
        ops.add_window(ctx, "w", "/tmp")
        storage.save(ctx, host)
        self.assertEqual(sorted(host.files), [f"{ctx.id}.json"])
        self.assertEqual(storage.load(ctx.id, host), ctx)
        self.assertEqual(storage.scan(host), ([ctx], []))
        self.assertEqual(storage.list_all(host), [ctx])
        storage.add_open_id(ctx.id, host)
        self.assertEqual(storage.load_open_ids(host), [ctx.id])
        storage.remove_open_id(ctx.id, host)
        self.assertEqual(storage.load_open_ids(host), [])
        self.assertTrue(storage.delete(ctx.id, host))
        self.assertFalse(storage.delete(ctx.id, host))
        self.assertEqual(sorted(host.files), [storage.OPEN_FILE])
        self.assertEqual(os.listdir(self._tmp.name), [])  # nothing was written on this machine

    def test_the_local_store_and_another_host_are_separate(self) -> None:
        host = MemoryHost()
        there, here = ops.new_context("there"), ops.new_context("here")
        storage.save(there, host)
        storage.save(here)
        self.assertIsNone(storage.load(there.id))
        self.assertIsNone(storage.load(here.id, host))
        self.assertEqual([w.label for w in storage.list_all()], ["here"])
        self.assertEqual([w.label for w in storage.list_all(host)], ["there"])

    def test_adding_an_open_id_keeps_the_ids_already_on_that_host(self) -> None:
        host = MemoryHost()
        storage.add_open_id("ctx-00000001", host)
        storage.add_open_id("ctx-00000002")  # the list on this machine
        storage.add_open_id("ctx-00000003", host)
        self.assertEqual(storage.load_open_ids(host), ["ctx-00000001", "ctx-00000003"])
        self.assertEqual(storage.load_open_ids(), ["ctx-00000002"])

    def test_a_damaged_file_on_another_host_is_named_the_same_way(self) -> None:
        host = MemoryHost()
        host.files["ctx-00000001.json"] = "{ truncated"
        contexts, problems = storage.scan(host)
        self.assertEqual(contexts, [])
        self.assertTrue(problems[0].startswith("ctx-00000001.json: JSONDecodeError"))
        with self.assertRaises(storage.StoreError):
            storage.load("ctx-00000001", host)


class StoreFileFormatTests(_StoreTest):
    def test_files_are_indented_json_ending_in_a_newline(self) -> None:
        # Another machine, or an older copy of this code, reads these files: the text is part of the contract.
        storage.save(Context(id="ctx-00000001", label="api"))
        storage.add_open_id("ctx-00000001")
        self.assertEqual(
            hosts.LOCAL.read("ctx-00000001.json"),
            '{\n  "id": "ctx-00000001",\n  "label": "api",\n  "tabs": [],\n  "version": 1\n}\n',
        )
        self.assertEqual(hosts.LOCAL.read(storage.OPEN_FILE), '[\n  "ctx-00000001"\n]\n')


class ZmxCommandTests(_StoreTest):
    def test_attach_and_kill_run_the_hosts_zmx_command(self) -> None:
        ctx = ops.new_context("api")
        a = ops.add_window(ctx, "w", None)
        storage.save(ctx)
        other = ops.new_context("other")
        ops.add_window(other, "w", None)
        storage.save(other)
        state = [{"id": 1, "tabs": [{"id": 2, "windows": [
            {"id": 5, "user_vars": {"kitty_context": ctx.id, "kitty_window": a.id}}]}]}]
        fake = FakeKitty(state)
        with mock.patch.object(hosts.Local, "zmx_argv", lambda self, *args: ["/somewhere/zmx", *args]), \
                mock.patch.object(kr, "_run", side_effect=fake), mock.patch.object(actions.subprocess, "run") as run:
            actions.new_window(5, where="tab")  # the launch in actions.py
            kr.open_context(other, anchor=None, new_os_window=True)  # the launch in kitty_remote.py
            actions.kill_window(5)
        launches = [c for c in fake.calls if c[0] == "launch"]
        self.assertEqual(len(launches), 2)
        for c in launches:
            self.assertEqual(c[c.index("/somewhere/zmx") + 1], "attach")
        self.assertEqual(run.call_args[0][0], ["/somewhere/zmx", "kill", a.id])


# ---- another machine over ssh (hosts.Ssh), the saved hosts, and the menu's host list ---------

import shutil  # noqa: E402

# A stand-in for the ssh program, enough of it for hosts.Ssh. The shared connection is a plain
# file at ControlPath. A command that would make the real ssh log in is written to the log as
# LOGIN. The remote command is run the way sshd runs it: the words joined with spaces and
# handed to the login shell, here with a clean environment and a home directory of its own.
FAKE_SSH = r'''
import os, subprocess, sys
args, opts, control, i = sys.argv[1:], {}, None, 0
while args[i] != "--":
    if args[i] in ("-t", "-n"):  # a terminal on the other machine, or nothing to read: nothing to do here
        i += 1
        continue
    if args[i] == "-G":  # print the settings ssh would use; nothing is contacted and nothing is logged
        sys.stdout.write(os.environ.get("FAKE_SSH_SETTINGS", "user someone\nserveraliveinterval 0\nserveralivecountmax 3\n"))
        sys.exit(int(os.environ.get("FAKE_SSH_SETTINGS_STATUS", "0")))
    if args[i] == "-o":
        key, _, value = args[i + 1].partition("=")
        if key == "ControlPath":
            if value.startswith('"') and value.endswith('"') and len(value) >= 2:
                out, j = [], 1
                while j < len(value) - 1:
                    if value[j] == "\\" and j + 1 < len(value) - 1:
                        out.append(value[j + 1])
                        j += 2
                    else:
                        out.append(value[j])
                        j += 1
                value = "".join(out)
            elif any(ch.isspace() for ch in value):
                sys.exit("fake ssh: unquoted whitespace in ControlPath")
            expanded, j = [], 0
            while j < len(value):
                if value[j] == "%":
                    if j + 1 >= len(value):
                        sys.exit("fake ssh: trailing % in ControlPath")
                    nxt = value[j + 1]
                    if nxt == "%":
                        expanded.append("%")
                    else:
                        expanded.append("<TOKEN:" + nxt + ">")
                    j += 2
                else:
                    expanded.append(value[j])
                    j += 1
            value = "".join(expanded)
        opts[key] = value
    elif args[i] == "-O":
        control = args[i + 1]
    else:
        sys.exit("fake ssh: unexpected argument " + args[i])
    i += 2
address, words, sock = args[i + 1], args[i + 2:], opts["ControlPath"]
up = os.path.exists(sock)
if control == "check":
    sys.exit(0 if up else 255)
if control == "exit":
    if up:
        os.remove(sock)
    sys.exit(0 if up else 255)
silent = os.environ.get("FAKE_SSH_SILENT")  # while this file is there, an open connection does not answer
if up and silent and os.path.exists(silent):
    import time
    time.sleep(3)  # longer than the tests wait for an answer; short, so that a test that does wait fails soon
    sys.exit(255)
with open(os.environ["FAKE_SSH_LOG"], "a") as log:
    if not up:
        if opts.get("ProxyCommand") == "false":
            sys.exit(255)  # no shared connection and no way to the network
        try:
            tty = os.open("/dev/tty", os.O_RDWR)
            job = ("own-group" if os.getpgrp() == os.getpid() else "shared-group") + \
                ("-foreground" if os.tcgetpgrp(tty) == os.getpgrp() else "-background")
        except OSError:
            job = "no-terminal"
        log.write("LOGIN " + address + " " + job + "\n")
        if os.environ.get("FAKE_SSH_ASK"):  # ask on the terminal, as the real ssh asks for a passphrase
            with open("/dev/tty", "r+b", buffering=0) as terminal:
                terminal.write(b"question: ")
                log.write("ANSWER " + repr(terminal.readline()) + "\n")
        if os.environ.get("FAKE_SSH_LINGER"):  # stay until something has been typed, and leave it unread
            import select
            with open("/dev/tty", "r+b", buffering=0) as terminal:
                terminal.write(b"logging in ")
                select.select([terminal], [], [], 10)
        if os.environ.get("FAKE_SSH_REFUSE"):
            sys.exit(255)
        if opts.get("ControlMaster") == "auto":
            open(sock, "w").close()  # like the real ssh, it does not create the directory
            if silent and os.path.exists(silent):
                os.remove(silent)  # a new connection answers
    log.write("RUN " + address + "\n")
env = {"PATH": os.environ.get("FAKE_SSH_REMOTE_PATH") or "/usr/bin:/bin", "HOME": os.environ["FAKE_SSH_REMOTE_HOME"]}
if os.environ.get("FAKE_SSH_REMOTE_STORE"):
    env["KITTY_CONTEXTS_DIR"] = os.environ["FAKE_SSH_REMOTE_STORE"]
sys.stdout.write(os.environ.get("FAKE_SSH_BANNER", ""))
sys.stdout.flush()
# As sshd does: the login shell starts in the home directory and reads this program's standard input.
sys.exit(subprocess.run([os.environ["FAKE_SSH_SHELL"], "-c", " ".join(words)], env=env, cwd=env["HOME"]).returncode)
'''


class _SshTest(_StoreTest):
    """hosts.Ssh against the stand-in ssh. $HOME is a temp dir, so the real ~/.ssh is never used."""

    def setUp(self) -> None:
        super().setUp()
        self._base = tempfile.TemporaryDirectory()
        base = pathlib.Path(self._base.name)
        self.remote_store = base / "remote_store"
        self.remote_store.mkdir()
        (base / "remote_home").mkdir()
        (base / "home").mkdir()
        self.log = base / "ssh.log"
        self.log.touch()
        fake = base / "ssh"
        fake.write_text(f"#!{sys.executable}\n{FAKE_SSH}")
        fake.chmod(0o755)
        self.fake = fake
        self._ssh_env = mock.patch.dict(os.environ, {
            "HOME": str(base / "home"),
            "FAKE_SSH_LOG": str(self.log),
            "FAKE_SSH_SHELL": shutil.which("sh"),
            "FAKE_SSH_REMOTE_HOME": str(base / "remote_home"),
            "FAKE_SSH_REMOTE_STORE": str(self.remote_store),
        })
        self._ssh_env.start()
        self._ssh_bin = mock.patch.object(hosts, "ssh_bin", return_value=str(fake))
        self._ssh_bin.start()
        self.host = hosts.Ssh("build.example")

    def tearDown(self) -> None:
        self._ssh_bin.stop()
        self._ssh_env.stop()
        self._base.cleanup()
        super().tearDown()

    def logged(self, word: str) -> int:
        return sum(1 for line in self.log.read_text().splitlines() if line.split()[0] == word)

    def use_config(self, config: dict) -> pathlib.Path:
        """Make `config` the config.json for the rest of the test. Returns the file."""
        path = pathlib.Path(self._base.name) / "config.json"
        path.write_text(json.dumps(config))
        patched = mock.patch.object(hosts, "CONFIG_FILE", path)
        patched.start()
        self.addCleanup(patched.stop)
        return path

    def remote_program(self, relative: str, body: str = "") -> pathlib.Path:
        """An executable file under the home directory of the 'other machine'."""
        path = pathlib.Path(os.environ["FAKE_SSH_REMOTE_HOME"]) / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"#!/bin/sh\n{body}\n")
        path.chmod(0o755)
        return path

    def remote_context(self, label: str) -> Context:
        """Store a context on the 'remote' machine, in the text the store writes."""
        ctx = ops.new_context(label)
        ops.add_window(ctx, "w", "/tmp")
        memory = MemoryHost()
        storage.save(ctx, memory)
        for name, text in memory.files.items():
            (self.remote_store / name).write_text(text)
        return ctx


class SshAddressTests(unittest.TestCase):
    def test_accepts_what_follows_ssh(self) -> None:
        for address in ("build", "build.example.com", "me@build.example.com", "me@[::1]", "host_1", "10.0.0.7"):
            with self.subTest(address=address):
                self.assertEqual(hosts.Ssh(address).address, address)

    def test_rejects_options_spaces_and_shell_syntax(self) -> None:
        bad = ("", "-oProxyCommand=x", "-v", "a b", "a;b", "a$(b)", "a`b`", "a|b", "a\nb", "build\n", "a'b", 'a"b',
               "a\\b", "a&b", "a>b", "~x", "a=b", None, 7)
        for address in bad:
            with self.subTest(address=address):
                with self.assertRaises(ValueError):
                    hosts.Ssh(address)


class SshCommandTests(_SshTest):
    """The command lines hosts.Ssh builds."""

    def test_the_shared_connection_has_one_socket_per_address_under_ssh_dir(self) -> None:
        path = pathlib.Path(self.host._control_path())
        self.assertEqual(path.parent, pathlib.Path(os.environ["HOME"]) / ".ssh")
        self.assertRegex(path.name, r"^kctx-[0-9a-f]{16}$")
        self.assertEqual(self.host._control_path(), hosts.Ssh("build.example")._control_path())
        self.assertNotEqual(self.host._control_path(), hosts.Ssh("other.example")._control_path())
        self.assertFalse(path.parent.exists())  # working out the path creates nothing

    def test_an_operation_cannot_log_in_by_itself(self) -> None:
        done = subprocess.CompletedProcess([], 0, stdout=b"", stderr=b"")
        with mock.patch.object(hosts.subprocess, "run", return_value=done) as run:
            self.host._run("echo hi")
        argv, kwargs = run.call_args[0][0], run.call_args[1]
        options = [argv[i + 1] for i, word in enumerate(argv) if word == "-o"]
        self.assertEqual(
            sorted(options),
            sorted([self.host._control_path_option(), "ControlMaster=no", "BatchMode=yes", "ProxyCommand=false"]),
        )
        # After `--` nothing is read as an option: the address, then the script as ONE word.
        self.assertEqual(argv[argv.index("--") + 1:], ["build.example", "sh -c 'echo hi'"])
        self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
        self.assertEqual(kwargs["timeout"], hosts.SSH_TIMEOUT)

    def test_connect_is_the_login_and_runs_as_a_job_on_the_terminal(self) -> None:
        with mock.patch.object(hosts, "_run_as_terminal_job") as job, mock.patch.object(hosts.Ssh, "connected", return_value=True):
            self.assertTrue(self.host.connect())
        self.assertEqual(job.call_args[1], {})
        (argv,) = job.call_args[0]
        options = [argv[i + 1] for i, word in enumerate(argv) if word == "-o"]
        self.assertEqual(
            sorted(options),
            sorted([self.host._control_path_option(), "ControlMaster=auto", f"ControlPersist={hosts.CONTROL_PERSIST}",
                    f"ServerAliveInterval={hosts.KEEPALIVE_SECONDS}", f"ServerAliveCountMax={hosts.KEEPALIVE_MISSES}"]),
        )
        self.assertEqual(argv[argv.index("--") + 1:], ["build.example", "true"])

    def test_connect_makes_the_directory_the_socket_goes_in(self) -> None:
        ssh_dir = pathlib.Path(os.environ["HOME"]) / ".ssh"
        self.assertFalse(ssh_dir.exists())
        self.assertTrue(self.host.connect())
        self.assertEqual(ssh_dir.stat().st_mode & 0o777, 0o700)
        self.host.disconnect()
        self.assertTrue(self.host.connect())  # and with the directory already there

    def test_with_no_terminal_the_login_runs_with_this_process_s_own_input_and_output(self) -> None:
        with mock.patch.object(hosts.os, "open", side_effect=OSError("no terminal")), \
                mock.patch.object(hosts.subprocess, "run") as run:
            hosts._run_as_terminal_job(["ssh", "somewhere"])
        self.assertEqual(run.call_args, mock.call(["ssh", "somewhere"]))  # nothing captured: ssh may still ask

    def _connect_in_a_session(self, terminal: str, ssh: str | None = None, typed: bytes = b"", after: bytes = b"") -> str:
        """Run connect() in a process that leads a session of its own, as the picker does in
        its tab. Returns how it went and who holds that session's terminal afterwards,
        followed by "settings-changed" if the terminal's settings are not what they were and
        by "input-left" if typed keys are still waiting to be read.

        terminal: "foreground" (the process holds a terminal, as in a kitty tab), "background"
        (another process group holds the terminal) or "none" (the session has no terminal).
        typed: keys typed on the terminal, once `after` has been printed on it.
        """
        import fcntl
        import pty
        import select
        import termios
        import time

        script = (
            "import os, select, signal, sys, termios\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "from contexts import hosts\n"
            "hosts.ssh_bin = lambda: sys.argv[2]\n"
            "tty = None if sys.argv[3] == 'none' else os.open('/dev/tty', os.O_RDWR)\n"
            "before = None if tty is None else termios.tcgetattr(tty)\n"
            "if sys.argv[3] == 'background':\n"
            "    other = os.fork()\n"
            "    if other == 0:\n"
            "        os.setpgid(0, 0); signal.pause()\n"
            "    os.setpgid(other, other); os.tcsetpgrp(tty, other)\n"
            "try:\n"
            "    how = 'connected' if hosts.Ssh('build.example').connect() else 'failed'\n"
            "except hosts.HostError:\n"
            "    how = 'host-error'\n"
            "mine = tty is not None and os.tcgetpgrp(tty) == os.getpgrp()\n"
            "notes = []\n"
            "if tty is not None and termios.tcgetattr(tty) != before:\n"
            "    notes.append('settings-changed')\n"
            "if tty is not None and select.select([tty], [], [], 0)[0]:\n"
            "    notes.append('input-left')\n"
            "print(how, 'no-terminal' if tty is None else 'holds-terminal' if mine else 'terminal-held-by-another', *notes)\n"
            "if sys.argv[3] == 'background':\n"
            "    os.kill(other, signal.SIGKILL)\n"
        )
        master = slave = None
        if terminal != "none":
            master, slave = pty.openpty()

        def lead_a_session() -> None:
            os.setsid()
            if slave is not None:
                fcntl.ioctl(slave, termios.TIOCSCTTY, 0)

        process = subprocess.Popen(
            [sys.executable, "-B", "-c", script, str(CONFIG_DIR), ssh or str(self.fake), terminal],
            stdin=subprocess.DEVNULL if slave is None else slave, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            preexec_fn=lead_a_session, text=True,
        )
        try:
            if typed:
                shown, deadline = b"", time.monotonic() + 15
                while after not in shown and time.monotonic() < deadline:
                    if select.select([master], [], [], 0.1)[0]:
                        shown += os.read(master, 1024)
                os.write(master, typed)
            printed, _ = process.communicate(timeout=15)  # a login that hangs fails the test here
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
            for fd in (master, slave):  # closing the terminal also ends whatever is left on it
                if fd is not None:
                    os.close(fd)
        return printed.strip()

    def test_the_login_is_a_foreground_job_of_its_own_and_the_terminal_comes_back(self) -> None:
        # In a group of its own, what ssh leaves running is not hung up when the tab closes.
        self.assertEqual(self._connect_in_a_session("foreground"), "connected holds-terminal")
        self.assertEqual(self.log.read_text().splitlines()[0], "LOGIN build.example own-group-foreground")

    def test_a_process_that_does_not_hold_the_terminal_does_not_take_it(self) -> None:
        self.assertEqual(self._connect_in_a_session("background"), "connected terminal-held-by-another")
        self.assertEqual(self.log.read_text().splitlines()[0], "LOGIN build.example shared-group-background")

    def test_in_a_session_without_a_terminal_the_login_just_runs(self) -> None:
        self.assertEqual(self._connect_in_a_session("none"), "connected no-terminal")
        self.assertEqual(self.log.read_text().splitlines()[0], "LOGIN build.example no-terminal")

    def test_ctrl_z_at_the_login_s_question_does_not_stop_the_login(self) -> None:
        # Nobody could type `fg` in the picker's tab: a stopped login would hang it for good.
        # With the suspend keys off, ctrl+z (and ctrl+y, a second suspend key on macOS) are
        # two more characters of the answer.
        with mock.patch.dict(os.environ, {"FAKE_SSH_ASK": "1"}):
            went = self._connect_in_a_session("foreground", typed=b"\x1a\x19answer\n", after=b"question: ")
        self.assertEqual(went, "connected holds-terminal")  # and the terminal's settings are back
        self.assertEqual(
            self.log.read_text().splitlines()[:2],
            ["LOGIN build.example own-group-foreground", "ANSWER b'\\x1a\\x19answer\\n'"],
        )

    def test_keys_typed_during_the_login_are_not_left_for_the_picker(self) -> None:
        # The stand-in ssh says when it is running and stays until the keys are there, unread.
        with mock.patch.dict(os.environ, {"FAKE_SSH_LINGER": "1"}):
            went = self._connect_in_a_session("foreground", typed=b"typed during the login\n", after=b"logging in ")
        self.assertEqual(went, "connected holds-terminal")

    def test_a_socket_directory_that_cannot_be_made_is_a_host_error_that_says_so(self) -> None:
        (pathlib.Path(os.environ["HOME"]) / ".ssh").write_text("a file where the directory should be")
        with self.assertRaises(hosts.HostError) as raised:
            self.host.connect()
        self.assertTrue(str(raised.exception).startswith("build.example: the login could not be started: "))
        self.assertIn(".ssh", str(raised.exception))
        self.assertEqual(self.log.read_text(), "")  # ssh was not run

    def test_an_ssh_that_cannot_be_started_is_a_host_error_and_the_terminal_comes_back(self) -> None:
        self.assertEqual(self._connect_in_a_session("foreground", ssh="/nonexistent/ssh"), "host-error holds-terminal")
        self.assertEqual(self._connect_in_a_session("none", ssh="/nonexistent/ssh"), "host-error no-terminal")
        self.assertEqual(self.log.read_text(), "")

    def test_checking_and_closing_ask_the_local_ssh_only(self) -> None:
        done = subprocess.CompletedProcess([], 0, stdout=b"", stderr=b"")
        with mock.patch.object(hosts.subprocess, "run", return_value=done) as run:
            self.assertTrue(self.host.connected())
            self.host.disconnect()
        for call, request in zip(run.call_args_list, ("check", "exit")):
            argv = call[0][0]
            self.assertEqual(argv[argv.index("-O") + 1], request)
            self.assertEqual(argv[argv.index("--") + 1:], ["build.example"])

    def test_the_read_script_survives_any_login_shell(self) -> None:
        # It is sent inside single quotes. A quote would end them; fish also reads \\ inside them.
        self.assertNotIn("'", hosts._READ_SCRIPT)
        self.assertNotIn("\\\\", hosts._READ_SCRIPT)
        self.assertIn("-$HOME/.local/share/kitty-contexts}", hosts._READ_SCRIPT.format(
            token="t", pattern="p", store=hosts.DEFAULT_STORE_DIR.replace("~", "$HOME", 1)))

    def test_a_pattern_or_name_a_shell_could_run_is_refused(self) -> None:
        self.host.connect()
        for bad in ("ctx-*.json; rm -rf x", "$(id)", "a b", "../x", "a/b", "x\n"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    self.host.read_many(bad)
                with self.assertRaises(ValueError):
                    self.host.read(bad)
        self.assertEqual(self.logged("RUN"), 1)

    def test_real_ssh_resolves_control_path_with_spaces_and_percent_in_home(self) -> None:
        real_ssh = shutil.which("ssh") or hosts.SSH_FALLBACK
        self.assertTrue(
            os.path.isfile(real_ssh) and os.access(real_ssh, os.X_OK),
            "L-003: real OpenSSH binary is unavailable",
        )
        base = pathlib.Path(self._base.name)
        for dirname in ("my home", "home%h", "home%q", "my 100%h home"):
            home = base / dirname
            home.mkdir(exist_ok=True)
            with self.subTest(home=dirname), mock.patch.dict(os.environ, {"HOME": str(home)}):
                host = hosts.Ssh("build.example")
                expected = host._control_path()
                argv = host._ssh(*hosts._REUSE)
                done = subprocess.run(
                    [real_ssh, "-F", "/dev/null", "-G", *argv[1:]],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                self.assertEqual(
                    done.returncode,
                    0,
                    "L-003: real ssh rejected ControlPath option: " + done.stderr.strip(),
                )
                settings = dict(
                    line.split(None, 1)
                    for line in done.stdout.splitlines()
                    if len(line.split(None, 1)) == 2
                )
                self.assertEqual(
                    settings.get("controlpath"),
                    expected,
                    "L-003: real ssh ControlPath differs from host._control_path()",
                )

    def test_fake_ssh_and_control_path_option_tests_work_with_spaces_and_percent_in_home(self) -> None:
        base = pathlib.Path(self._base.name)
        (self.remote_store / "ctx-00000001.json").write_text("{}\n")
        for dirname in ("my home", "home%h", "my 100%h home"):
            home = base / dirname
            home.mkdir(exist_ok=True)
            with self.subTest(home=dirname), mock.patch.dict(os.environ, {"HOME": str(home)}):
                host = hosts.Ssh("build.example")
                self.assertTrue(host.connect())
                self.assertTrue(host.connected())
                self.assertEqual(host.read_many("ctx-*.json"), [("ctx-00000001.json", "{}\n")])
                host.disconnect()
                self.assertFalse(host.connected())

        with self.subTest(fake_ssh="rejects_unquoted_space"):
            raw_space_home = base / "raw space"
            (raw_space_home / ".ssh").mkdir(parents=True, exist_ok=True)
            raw_sock = str(raw_space_home / ".ssh" / "kctx-rawspace")
            bad_unquoted = subprocess.run(
                [str(self.fake), "-o", f"ControlPath={raw_sock}", "-o", "ControlMaster=auto", "--", "build.example", "true"],
                capture_output=True,
                text=True,
                stdin=subprocess.DEVNULL,
                timeout=5,
            )
            self.assertNotEqual(bad_unquoted.returncode, 0)
            self.assertFalse(os.path.exists(raw_sock))

        with self.subTest(fake_ssh="rejects_unescaped_percent"):
            raw_pct_home = base / "raw%h"
            (raw_pct_home / ".ssh").mkdir(parents=True, exist_ok=True)
            raw_pct_sock = str(raw_pct_home / ".ssh" / "kctx-rawpct")
            subprocess.run(
                [str(self.fake), "-o", f"ControlPath={raw_pct_sock}", "-o", "ControlMaster=auto", "--", "build.example", "true"],
                capture_output=True,
                text=True,
                stdin=subprocess.DEVNULL,
                timeout=5,
            )
            self.assertFalse(os.path.exists(raw_pct_sock))

        option_cases = (
            (SshCommandTests, "test_an_operation_cannot_log_in_by_itself"),
            (SshCommandTests, "test_connect_is_the_login_and_runs_as_a_job_on_the_terminal"),
            (SshWriteTests, "test_the_text_goes_on_standard_input_and_the_command_cannot_log_in"),
            (AttachCommandTests, "test_it_asks_for_a_terminal_and_cannot_log_in_by_itself"),
            (BackgroundActionTests, "test_a_captured_zmx_command_goes_over_the_shared_connection_and_cannot_log_in"),
        )
        tmpdir = base / "tmp dir%h"
        tmpdir.mkdir(exist_ok=True)
        with mock.patch.dict(os.environ, {"TMPDIR": str(tmpdir)}), mock.patch.object(tempfile, "tempdir", None):
            for cls, name in option_cases:
                with self.subTest(case=f"{cls.__name__}.{name}"):
                    result = unittest.TestResult()
                    cls(name).run(result)
                    problems = result.failures + result.errors
                    detail = problems[0][1] if problems else ""
                    self.assertTrue(result.wasSuccessful(), detail)


class SshReadTests(_SshTest):
    """Reading store files from another machine, through the stand-in ssh and a real shell."""

    def test_without_a_connection_it_fails_at_once_and_never_logs_in(self) -> None:
        self.remote_context("api")
        self.assertFalse(self.host.connected())
        for read in (lambda: self.host.read_many("ctx-*.json"), lambda: self.host.read("ctx-00000001.json"),
                     lambda: storage.scan(self.host), lambda: storage.load("ctx-00000001", self.host),
                     lambda: storage.load_open_ids(self.host)):
            with self.assertRaises(hosts.HostError) as raised:
                read()
            self.assertEqual(str(raised.exception), "build.example: not connected")
        self.assertEqual(self.log.read_text(), "")  # no login, and nothing ran

    def test_connect_logs_in_once_and_the_connection_is_reused(self) -> None:
        self.assertTrue(self.host.connect())
        self.assertTrue(self.host.connected())
        self.host.read_many("ctx-*.json")
        self.host.read_many("ctx-*.json")
        self.assertEqual(self.logged("LOGIN"), 1)
        self.host.disconnect()
        self.assertFalse(self.host.connected())
        with self.assertRaises(hosts.HostError):
            self.host.read_many("ctx-*.json")
        self.assertEqual(self.logged("LOGIN"), 1)

    def test_a_refused_login_leaves_no_connection(self) -> None:
        with mock.patch.dict(os.environ, {"FAKE_SSH_REFUSE": "1"}):
            self.assertFalse(self.host.connect())
        self.assertFalse(self.host.connected())

    def test_files_come_back_exactly_under_every_login_shell(self) -> None:
        texts = {
            "ctx-00000001.json": '{"label": "caf\u00e9 \u2603"}\n',
            "ctx-00000002.json": "no newline at the end",
            "ctx-00000003.json": "",
            "ctx-00000004.json": "line\n\n$HOME `id` $(id) 'q' \"d\" \\n %s\n FILE ctx-9.json\n END\n",
            "_open.json": "[]\n",  # not matched by the pattern
        }
        for name, text in texts.items():
            (self.remote_store / name).write_bytes(text.encode("utf-8"))
        self.host.connect()
        expected = [(name, text) for name, text in sorted(texts.items()) if name != "_open.json"]
        for shell in ("sh", "bash", "zsh", "fish", "dash"):
            with self.subTest(shell=shell):
                if not shutil.which(shell):
                    self.skipTest(f"{shell} is not installed")
                with mock.patch.dict(os.environ, {"FAKE_SSH_SHELL": shutil.which(shell)}):
                    self.assertEqual(self.host.read_many("ctx-*.json"), expected)
                    self.assertEqual(self.host.read("_open.json"), "[]\n")

    def test_what_the_login_shell_prints_first_is_ignored(self) -> None:
        (self.remote_store / "ctx-00000001.json").write_text("{}\n")
        self.host.connect()
        with mock.patch.dict(os.environ, {"FAKE_SSH_BANNER": "Welcome to build!\nLast login: today\n"}):
            self.assertEqual(self.host.read_many("ctx-*.json"), [("ctx-00000001.json", "{}\n")])

    def test_the_store_directory_defaults_to_the_one_local_uses(self) -> None:
        self.host.connect()
        home = pathlib.Path(os.environ["FAKE_SSH_REMOTE_HOME"])
        with mock.patch.dict(os.environ, {"FAKE_SSH_REMOTE_STORE": ""}):
            self.assertEqual(self.host.read_many("ctx-*.json"), [])  # no directory yet: empty, not an error
            store = home / ".local" / "share" / "kitty-contexts"
            store.mkdir(parents=True)
            (store / "ctx-00000001.json").write_text("there\n")
            self.assertEqual(self.host.read_many("ctx-*.json"), [("ctx-00000001.json", "there\n")])
        self.assertEqual(pathlib.Path(hosts.DEFAULT_STORE_DIR).parts[1:], store.relative_to(home).parts)

    def test_one_missing_file_is_file_not_found(self) -> None:
        self.host.connect()
        with self.assertRaises(FileNotFoundError):
            self.host.read("ctx-00000001.json")
        self.assertIsNone(storage.load("ctx-00000001", self.host))
        self.assertEqual(storage.load_open_ids(self.host), [])

    def test_a_file_that_cannot_be_read_or_decoded_does_not_hide_the_others(self) -> None:
        (self.remote_store / "ctx-00000001.json").write_text("fine\n")
        (self.remote_store / "ctx-00000002.json").write_bytes(b"\xff\xfe not utf-8")
        (self.remote_store / "ctx-00000003.json").mkdir()  # cat fails on a directory, for any user
        (self.remote_store / "ctx-odd name.json").write_text("x")
        self.host.connect()
        found = dict(self.host.read_many("ctx-*.json"))
        self.assertEqual(sorted(found), ["ctx-00000001.json", "ctx-00000002.json", "ctx-00000003.json", "ctx-odd?name.json"])
        self.assertEqual(found["ctx-00000001.json"], "fine\n")
        self.assertIsInstance(found["ctx-00000002.json"], UnicodeDecodeError)
        self.assertIsInstance(found["ctx-00000003.json"], OSError)
        self.assertNotIsInstance(found["ctx-00000003.json"], hosts.HostError)
        self.assertIsInstance(found["ctx-odd?name.json"], ValueError)
        with self.assertRaises(OSError):
            self.host.read("ctx-00000003.json")

    def test_filename_with_newline_is_reported_as_unexpected_not_misparsed(self) -> None:
        ctx = self.remote_context("api")
        valid_name = f"{ctx.id}.json"
        valid_text = (self.remote_store / valid_name).read_text()
        nl_name = f"{ctx.id}.json\nextra.json"
        multi_nl_name = "ctx-00000002.json\nline2\n.json"
        (self.remote_store / nl_name).write_text("x")
        (self.remote_store / multi_nl_name).write_text("y")
        self.host.connect()

        entries = self.host.read_many("ctx-*.json")
        expected_bad = [f"{ctx.id}.json?extra.json", "ctx-00000002.json?line2?.json"]
        self.assertEqual(
            [name for name, _ in entries],
            sorted([valid_name, *expected_bad]),
            "L-004: filename with newline was misparsed by read_many",
        )
        found = dict(entries)
        self.assertEqual(
            found[valid_name],
            valid_text,
            "L-004: valid file content corrupted by newline filename",
        )
        for bad_name in expected_bad:
            self.assertIsInstance(
                found[bad_name],
                ValueError,
                "L-004: newline filename not reported as ValueError",
            )
            self.assertNotIsInstance(found[bad_name], UnicodeDecodeError)

        contexts, problems = storage.scan(self.host)
        self.assertEqual(contexts, [ctx])
        self.assertEqual(
            [p.split(":")[0] for p in problems],
            sorted(expected_bad),
            "L-004: scan misattributed newline filename problem",
        )

    def test_read_takes_one_file_name_not_a_pattern(self) -> None:
        (self.remote_store / "ctx-00000001.json").write_text("{}\n")
        self.host.connect()
        before = self.logged("RUN")
        with self.assertRaises(ValueError) as raised:
            self.host.read("ctx-*.json")
        self.assertNotIsInstance(raised.exception, OSError)  # not "file not found": nothing was asked
        self.assertEqual(self.logged("RUN"), before)

    def test_a_failure_on_the_host_is_a_host_error_with_its_last_line(self) -> None:
        done = subprocess.CompletedProcess([], 3, stdout=b"", stderr=b"warning\nsh: cannot fork\n")
        with mock.patch.object(hosts.subprocess, "run", return_value=done), \
                mock.patch.object(hosts.Ssh, "connected", return_value=True):
            with self.assertRaises(hosts.HostError) as raised:
                self.host.read_many("ctx-*.json")
        self.assertEqual(str(raised.exception), "build.example: sh: cannot fork")
        quiet = subprocess.CompletedProcess([], 3, stdout=b"", stderr=b"")
        with mock.patch.object(hosts.subprocess, "run", return_value=quiet), \
                mock.patch.object(hosts.Ssh, "connected", return_value=True):
            with self.assertRaises(hosts.HostError) as raised:
                self.host.read_many("ctx-*.json")
        self.assertEqual(str(raised.exception), "build.example: ssh exited with status 3")

    def test_no_answer_and_no_ssh_program_are_host_errors(self) -> None:
        for failure, text in ((subprocess.TimeoutExpired("ssh", 15), "no answer after 15 seconds"),
                              (FileNotFoundError("ssh"), "cannot run ssh")):
            with mock.patch.object(hosts.subprocess, "run", side_effect=failure):
                with self.assertRaises(hosts.HostError) as raised:
                    self.host.read_many("ctx-*.json")
                self.assertIn(text, str(raised.exception))
                self.assertFalse(self.host.connected())
                self.host.disconnect()  # must not raise

    def test_a_reply_that_is_cut_short_is_a_host_error(self) -> None:
        whole = b"T FILE ctx-00000001.json\n{}\n\nT ok\nT END\n"
        self.assertEqual(hosts._parse_read_reply(whole, "T"), [("ctx-00000001.json", "{}\n")])
        self.assertEqual(hosts._parse_read_reply(b"T END\n", "T"), [])
        for cut in (b"", whole[:-1], whole[:-7], b"T FILE ctx-00000001.json\n{}\nT END\n"):
            with self.subTest(cut=cut):
                with self.assertRaises(hosts.HostError):
                    hosts._parse_read_reply(cut, "T")
        with mock.patch.object(hosts.Ssh, "_run", return_value=whole[:-1]):
            with self.assertRaises(hosts.HostError) as raised:
                self.host.read_many("ctx-*.json")
        self.assertEqual(str(raised.exception), "build.example: the reply was cut short")

    def test_a_status_line_the_script_does_not_write_is_a_host_error(self) -> None:
        for garbled in (b"T FILE ctx-00000001.json\n{}\n\nT garbled\nT END\n", b"T FILE ctx-00000001.json\nok\nT END\n"):
            with self.subTest(garbled=garbled):
                with self.assertRaises(hosts.HostError):
                    hosts._parse_read_reply(garbled, "T")
        ((name, error),) = hosts._parse_read_reply(b"T FILE ctx-00000001.json\n\nT unreadable\nT END\n", "T")
        self.assertEqual(name, "ctx-00000001.json")
        self.assertIsInstance(error, OSError)
        self.assertNotIsInstance(error, hosts.HostError)  # that one file, not the host

    def test_file_names_in_a_reply_come_back_sorted(self) -> None:
        reply = b"T FILE ctx-b.json\n2\nT ok\nT FILE ctx-a.json\n1\nT ok\nT END\n"
        self.assertEqual(hosts._parse_read_reply(reply, "T"), [("ctx-a.json", "1"), ("ctx-b.json", "2")])

    def test_every_read_uses_a_fresh_marker(self) -> None:
        self.host.connect()
        with mock.patch.object(hosts.secrets, "token_hex", wraps=hosts.secrets.token_hex) as token:
            self.host.read_many("ctx-*.json")
            self.host.read_many("ctx-*.json")
        self.assertEqual([c[0] for c in token.call_args_list], [(16,), (16,)])


class StoreOverSshTests(_SshTest):
    """storage.py on a host reached over ssh: the same files mean the same contexts."""

    def test_scan_lists_the_remote_contexts_in_one_round_trip(self) -> None:
        api, web = self.remote_context("web"), self.remote_context("api")
        (self.remote_store / "ctx-0000000d.json").write_text("{ truncated")
        self.host.connect()
        before = self.logged("RUN")
        contexts, problems = storage.scan(self.host)
        self.assertEqual(self.logged("RUN") - before, 1)
        self.assertEqual(contexts, [web, api])  # sorted by label: api, web
        self.assertEqual(len(problems), 1)
        self.assertTrue(problems[0].startswith("ctx-0000000d.json: JSONDecodeError"))
        self.assertEqual(storage.load(api.id, self.host), api)
        self.assertEqual(storage.scan(), ([], []))  # this machine's own store is another place

    def test_scan_asks_any_host_once(self) -> None:
        host = MemoryHost()
        for label in ("a", "b", "c"):
            storage.save(ops.new_context(label), host)
        with mock.patch.object(host, "read_many", wraps=host.read_many) as many, \
                mock.patch.object(host, "read", wraps=host.read) as one, \
                mock.patch.object(host, "names", wraps=host.names) as names:
            self.assertEqual(len(storage.scan(host)[0]), 3)
        self.assertEqual((many.call_count, one.call_count), (1, 0))
        self.assertEqual([c[0] for c in many.call_args_list], [("ctx-*.json",)])
        self.assertEqual(names.call_count, 1)  # MemoryHost.read_many's own use

    def test_a_host_that_cannot_be_used_is_not_an_empty_or_damaged_store(self) -> None:
        class Down(MemoryHost):
            def read(self, name):
                raise hosts.HostError("build: not connected")

            def read_many(self, pattern):
                raise hosts.HostError("build: not connected")

        down = Down()
        for use in (lambda: storage.scan(down), lambda: storage.list_all(down), lambda: storage.load("ctx-00000001", down),
                    lambda: storage.load_open_ids(down), lambda: storage.add_open_id("ctx-00000001", down),
                    lambda: storage.remove_open_id("ctx-00000001", down)):
            with self.assertRaises(hosts.HostError) as raised:
                use()
            self.assertNotIsInstance(raised.exception, storage.StoreError)
        self.assertEqual(down.files, {})  # the open list was not overwritten with a guess

    def test_one_file_reported_as_failed_by_the_host_is_skipped_by_name(self) -> None:
        class OneBad(MemoryHost):
            def read_many(self, pattern):
                return [("ctx-00000001.json", PermissionError(13, "Permission denied")), *super().read_many(pattern)]

        host = OneBad()
        good = ops.new_context("good")
        storage.save(good, host)
        contexts, problems = storage.scan(host)
        self.assertEqual(contexts, [good])
        self.assertEqual(problems, ["ctx-00000001.json: PermissionError: [Errno 13] Permission denied"])

    def test_loading_a_file_that_cannot_be_read_names_it(self) -> None:
        class Unreadable(MemoryHost):
            def read(self, name):
                raise PermissionError(13, "Permission denied")

        with self.assertRaises(storage.StoreError) as raised:
            storage.load("ctx-00000001", Unreadable())
        self.assertEqual(str(raised.exception), "ctx-00000001.json: PermissionError: [Errno 13] Permission denied")

        class Undecodable(MemoryHost):
            def read(self, name):
                return b"\xff".decode("utf-8")

        with self.assertRaises(storage.StoreError) as raised:
            storage.load("ctx-00000001", Undecodable())
        self.assertTrue(str(raised.exception).startswith("ctx-00000001.json: UnicodeDecodeError"))

    def test_a_file_deleted_while_listing_is_skipped_silently(self) -> None:
        class Gone(MemoryHost):
            def read_many(self, pattern):
                return [("ctx-00000001.json", FileNotFoundError("ctx-00000001.json"))]

        self.assertEqual(storage.scan(Gone()), ([], []))


class LocalReadManyTests(_StoreTest):
    def test_gives_every_matching_file_with_its_text_sorted(self) -> None:
        for name in ("ctx-b.json", "ctx-a.json", "_open.json", "ctx-c.txt"):
            hosts.LOCAL.write(name, name.upper())
        self.assertEqual(hosts.LOCAL.read_many("ctx-*.json"), [("ctx-a.json", "CTX-A.JSON"), ("ctx-b.json", "CTX-B.JSON")])

    def test_is_empty_when_there_is_no_store_directory(self) -> None:
        with mock.patch.dict(os.environ, {"KITTY_CONTEXTS_DIR": os.path.join(self._tmp.name, "absent")}):
            self.assertEqual(hosts.LOCAL.read_many("ctx-*.json"), [])

    def test_a_file_that_cannot_be_read_comes_with_its_error(self) -> None:
        hosts.LOCAL.write("ctx-a.json", "fine")
        os.mkdir(os.path.join(self._tmp.name, "ctx-b.json"))  # reading a directory fails, for any user
        with open(os.path.join(self._tmp.name, "ctx-c.json"), "wb") as f:
            f.write(b"\xff\xfe")
        with mock.patch.object(hosts.Local, "read", side_effect=hosts.Local.read, autospec=True) as read:
            found = dict(hosts.LOCAL.read_many("ctx-*.json"))
        self.assertEqual(read.call_count, 3)
        self.assertEqual(found["ctx-a.json"], "fine")
        self.assertIsInstance(found["ctx-b.json"], OSError)
        self.assertEqual(sorted(found), ["ctx-a.json", "ctx-b.json", "ctx-c.json"])
        contexts, problems = storage.scan()
        self.assertEqual(contexts, [])
        self.assertEqual([p.split(":")[0] for p in problems], ["ctx-a.json", "ctx-b.json", "ctx-c.json"])
        self.assertIn("IsADirectoryError", problems[1])


class SavedHostsTests(_StoreTest):
    """The list of remote hosts, kept in this machine's store."""

    def test_add_list_replace_and_remove(self) -> None:
        self.assertEqual(hosts.saved(), {})
        hosts.add("devbox", "me@build.example.com")
        hosts.add("lab", "lab")
        self.assertEqual(hosts.saved(), {"devbox": "me@build.example.com", "lab": "lab"})
        hosts.add("lab", "lab2")
        self.assertEqual(hosts.saved()["lab"], "lab2")
        self.assertTrue(hosts.remove("lab"))
        self.assertFalse(hosts.remove("lab"))
        self.assertEqual(hosts.saved(), {"devbox": "me@build.example.com"})

    def test_the_file_is_in_the_local_store_and_is_not_a_context(self) -> None:
        hosts.add("devbox", "build")
        self.assertEqual(
            hosts.LOCAL.read(hosts.HOSTS_FILE), '{\n  "version": 1,\n  "hosts": {\n    "devbox": "build"\n  }\n}\n'
        )
        self.assertEqual(os.listdir(self._tmp.name), ["hosts.json"])
        self.assertEqual(storage.scan(), ([], []))
        self.assertEqual(storage.load_open_ids(), [])

    def test_bad_names_and_addresses_are_refused_and_nothing_is_saved(self) -> None:
        for label, address in (("", "build"), ("has space", "build"), ("-x", "build"), ("a" * 33, "build"), ("a/b", "build"),
                               ("ok\n", "build"), ("ok", "-oProxyCommand=x"), ("ok", "a b"), ("ok", ""), (None, "build")):
            with self.subTest(label=label, address=address):
                with self.assertRaises(ValueError):
                    hosts.add(label, address)
        self.assertEqual(os.listdir(self._tmp.name), [])

    def test_a_damaged_list_is_an_error_and_is_never_overwritten(self) -> None:
        damaged = ("{ truncated", "[]", '{"version": 1}', '{"hosts": []}', '{"hosts": {"ok": 7}}',
                   '{"hosts": {"bad name": "build"}}', '{"hosts": {"ok": "-oProxyCommand=x"}}', '{"hosts": null}')
        for text in damaged:
            with self.subTest(text=text):
                hosts.LOCAL.write(hosts.HOSTS_FILE, text)
                for use in (hosts.saved, lambda: hosts.add("new", "build"), lambda: hosts.remove("new")):
                    with self.assertRaises(ValueError) as raised:
                        use()
                    self.assertTrue(str(raised.exception).startswith("hosts.json: "), str(raised.exception))
                self.assertEqual(hosts.LOCAL.read(hosts.HOSTS_FILE), text)

    def test_a_list_from_a_newer_version_is_refused_and_not_rewritten(self) -> None:
        text = '{"version": 2, "hosts": {"devbox": "build"}}'
        hosts.LOCAL.write(hosts.HOSTS_FILE, text)
        for use in (hosts.saved, lambda: hosts.add("new", "build"), lambda: hosts.remove("devbox")):
            with self.assertRaises(ValueError) as raised:
                use()
            self.assertEqual(str(raised.exception), "hosts.json: ValueError: unsupported version 2")
        self.assertEqual(hosts.LOCAL.read(hosts.HOSTS_FILE), text)
        hosts.LOCAL.write(hosts.HOSTS_FILE, '{"hosts": {"devbox": "build"}}')  # no version: read as version 1
        self.assertEqual(hosts.saved(), {"devbox": "build"})

    def test_a_list_that_cannot_be_read_is_an_error_too(self) -> None:
        os.mkdir(os.path.join(self._tmp.name, hosts.HOSTS_FILE))
        with self.assertRaises(ValueError) as raised:
            hosts.saved()
        self.assertTrue(str(raised.exception).startswith("hosts.json: IsADirectoryError"))


class HostsMenuTests(_SshTest):
    """The menu's "Remote hosts": add a host, forget one, connect, and list its contexts."""

    def _run(self, ui: "ScriptedUI") -> bool:
        from contexts import menu

        return menu.run("hosts", menu.Caller(anchor=5, self_id=8), ui.as_ui())

    def test_it_is_in_the_base_menu(self) -> None:
        from contexts import menu

        self.assertEqual(menu.BASE_MENU[-1], "hosts")
        self.assertEqual(sorted(menu.BASE_MENU), sorted(menu.COMMANDS))

    def test_adding_a_host_connects_once_and_lists_its_contexts(self) -> None:
        from contexts import menu

        ctx = self.remote_context("api")
        ui = ScriptedUI(picks=[(None, 0), None], asks=["devbox", "build.example"])
        self.assertTrue(self._run(ui))
        self.assertEqual(hosts.saved(), {"devbox": "build.example"})
        self.assertEqual(ui.items, [["Add a host"], ["New context on devbox", menu.ctx_label(ctx)]])
        self.assertEqual(ui.prompts, ["host> ", "devbox> "])
        for header in filter(None, ui.headers):  # fzf cuts a header line at the window's width
            self.assertLessEqual(max(len(line) for line in header.splitlines()), 64)
        self.assertIn("Connecting to build.example", ui.said[0])
        self.assertEqual(self.logged("LOGIN"), 1)
        self.assertEqual(os.listdir(self._tmp.name), ["hosts.json"])  # nothing about the remote context is kept here

    def test_a_connected_host_is_listed_without_logging_in_again(self) -> None:
        ctx = self.remote_context("api")
        hosts.add("devbox", "build.example")
        hosts.add("lab", "lab.example")
        self.host.connect()
        ui = ScriptedUI(picks=[(None, 1), None])
        self.assertTrue(self._run(ui))
        self.assertEqual(
            ui.items[0], ["Add a host", "devbox  (build.example, connected)", "lab  (lab.example, not connected)"]
        )
        self.assertEqual(len(ui.items[1]), 2)
        self.assertIn(ctx.label, ui.items[1][1])
        self.assertEqual(ui.said, [])
        self.assertEqual(self.logged("LOGIN"), 1)

    def test_leaving_the_list_of_a_host_s_contexts_changes_nothing(self) -> None:
        self.remote_context("api")
        hosts.add("devbox", "build.example")
        self.host.connect()
        before = sorted((p.name, p.read_bytes()) for p in self.remote_store.iterdir())
        from contexts import menu

        with mock.patch.object(menu.kr, "_run") as kitty:
            self.assertTrue(self._run(ScriptedUI(picks=[(None, 1), None])))
        kitty.assert_not_called()
        self.assertEqual(sorted((p.name, p.read_bytes()) for p in self.remote_store.iterdir()), before)

    def test_cancelling_the_host_list_contacts_no_host(self) -> None:
        hosts.add("devbox", "build.example")
        self.assertTrue(self._run(ScriptedUI(picks=[None])))
        self.assertEqual(self.log.read_text(), "")

    def test_a_failed_login_is_a_failure_that_stays_on_screen(self) -> None:
        hosts.add("devbox", "build.example")
        ui = ScriptedUI(picks=[(None, 1)])
        with mock.patch.dict(os.environ, {"FAKE_SSH_REFUSE": "1"}):
            self.assertFalse(self._run(ui))
        self.assertEqual(ui.said[-1], "Failed: could not connect to build.example")
        self.assertEqual(len(ui.items), 1)  # no context list was shown

    def test_damaged_remote_files_are_named_above_the_list(self) -> None:
        self.remote_context("api")
        (self.remote_store / "ctx-0000000d.json").write_text("{ truncated")
        hosts.add("devbox", "build.example")
        ui = ScriptedUI(picks=[(None, 1), None])
        self.assertTrue(self._run(ui))
        self.assertIn("skipped ctx-0000000d.json: JSONDecodeError", ui.headers[1])

    def test_only_damaged_remote_files_are_named_above_an_otherwise_empty_list(self) -> None:
        (self.remote_store / "ctx-0000000d.json").write_text("{ truncated")
        hosts.add("devbox", "build.example")
        ui = ScriptedUI(picks=[(None, 1), None])
        self.assertTrue(self._run(ui))
        self.assertEqual(ui.items[1], ["New context on devbox"])
        self.assertIn("skipped ctx-0000000d.json: JSONDecodeError", ui.headers[1])

    def test_forgetting_a_host_closes_its_connection_and_asks_first(self) -> None:
        self.remote_context("api")
        hosts.add("devbox", "build.example")
        self.host.connect()
        ui = ScriptedUI(picks=[("ctrl-x", 1)], confirms=[False])
        self.assertTrue(self._run(ui))
        self.assertEqual(hosts.saved(), {"devbox": "build.example"})
        self.assertTrue(self.host.connected())
        ui = ScriptedUI(picks=[("ctrl-x", 1)], confirms=[True])
        self.assertTrue(self._run(ui))
        self.assertEqual(hosts.saved(), {})
        self.assertFalse(self.host.connected())
        self.assertEqual(len(list(self.remote_store.iterdir())), 1)  # the context on the host is untouched

    def test_ctrl_x_on_add_a_host_does_nothing(self) -> None:
        ui = ScriptedUI(picks=[("ctrl-x", 0)])  # no answers scripted: asking for a name would fail
        self.assertTrue(self._run(ui))
        self.assertEqual((ui.prompts, ui.said, hosts.saved()), (["host> "], [], {}))

    def test_the_host_list_offers_ctrl_x(self) -> None:
        from contexts import menu

        offered = []

        def choose(items, prompt, expect=(), header=None):
            offered.append(expect)
            return None

        ui = menu.UI(choose=choose, ask=None, confirm=None, say=None)
        self.assertTrue(menu.run("hosts", menu.Caller(anchor=5, self_id=8), ui))
        self.assertEqual(offered, [("ctrl-x",)])

    def test_a_blank_or_cancelled_answer_adds_nothing(self) -> None:
        for asks in ([""], [None], ["devbox", ""], ["devbox", None]):
            with self.subTest(asks=asks):
                self.assertTrue(self._run(ScriptedUI(picks=[(None, 0)], asks=asks)))
                self.assertEqual(hosts.saved(), {})
        self.assertEqual(self.log.read_text(), "")

    def test_a_bad_address_is_a_failure_and_adds_nothing(self) -> None:
        ui = ScriptedUI(picks=[(None, 0)], asks=["devbox", "-oProxyCommand=evil"])
        self.assertFalse(self._run(ui))
        self.assertIn("not an ssh address", ui.said[-1])
        self.assertEqual(hosts.saved(), {})
        self.assertEqual(self.log.read_text(), "")

    def test_a_damaged_host_list_is_a_failure_that_names_the_file(self) -> None:
        hosts.LOCAL.write(hosts.HOSTS_FILE, "{ truncated")
        ui = ScriptedUI(picks=[])
        self.assertFalse(self._run(ui))
        self.assertTrue(ui.said[-1].startswith("Failed: hosts.json: "))
        self.assertEqual(hosts.LOCAL.read(hosts.HOSTS_FILE), "{ truncated")


# ---- contexts on another machine: writing, zmx there, attaching, opening ---------------------


class SshWriteTests(_SshTest):
    """Writing a store file on another machine, through the stand-in ssh and a real shell."""

    def test_what_is_written_is_what_is_there_under_every_login_shell(self) -> None:
        texts = ['{"label": "caf\u00e9 \u2603"}\n', "no newline at the end", "", "$HOME `id` $(id) 'q' \"d\" \\n %s\n\n"]
        self.host.connect()
        for shell in ("sh", "bash", "zsh", "fish", "dash"):
            with self.subTest(shell=shell):
                if not shutil.which(shell):
                    self.skipTest(f"{shell} is not installed")
                with mock.patch.dict(os.environ, {"FAKE_SSH_SHELL": shutil.which(shell)}):
                    for text in texts:
                        self.host.write("ctx-00000001.json", text)
                        self.assertEqual((self.remote_store / "ctx-00000001.json").read_bytes(), text.encode("utf-8"))
                        self.assertEqual(self.host.read("ctx-00000001.json"), text)
        self.assertEqual(os.listdir(self.remote_store), ["ctx-00000001.json"])  # no temporary file is left

    def test_the_store_directory_is_made_when_it_is_not_there(self) -> None:
        self.host.connect()
        with mock.patch.dict(os.environ, {"FAKE_SSH_REMOTE_STORE": ""}):
            self.host.write("ctx-00000001.json", "{}\n")
        store = pathlib.Path(os.environ["FAKE_SSH_REMOTE_HOME"]) / ".local" / "share" / "kitty-contexts"
        self.assertEqual((store / "ctx-00000001.json").read_text(), "{}\n")

    def test_text_that_does_not_arrive_whole_leaves_the_old_file(self) -> None:
        self.host.connect()
        self.host.write("ctx-00000001.json", "old\n")
        script = hosts._WRITE_SCRIPT.format(store="$HOME/unused", name="ctx-00000001.json", size=100)
        with self.assertRaises(hosts.HostError) as raised:
            self.host._run(script, b"only part of it")
        self.assertEqual(str(raised.exception), "build.example: the file did not arrive whole")
        self.assertEqual((self.remote_store / "ctx-00000001.json").read_text(), "old\n")
        self.assertEqual(os.listdir(self.remote_store), ["ctx-00000001.json"])

    def test_the_text_goes_on_standard_input_and_the_command_cannot_log_in(self) -> None:
        done = subprocess.CompletedProcess([], 0, stdout=b"", stderr=b"")
        with mock.patch.object(hosts.subprocess, "run", return_value=done) as run:
            self.host.write("ctx-00000001.json", "caf\u00e9")
        argv, kwargs = run.call_args[0][0], run.call_args[1]
        options = [argv[i + 1] for i, word in enumerate(argv) if word == "-o"]
        self.assertEqual(
            sorted(options),
            sorted([self.host._control_path_option(), "ControlMaster=no", "BatchMode=yes", "ProxyCommand=false"]),
        )
        self.assertEqual(kwargs["input"], "caf\u00e9".encode("utf-8"))
        self.assertNotIn("stdin", kwargs)
        self.assertEqual(kwargs["timeout"], hosts.SSH_TIMEOUT)
        self.assertIn("-ne 5 ]", argv[-1])  # the size in bytes, not in characters

    def test_without_a_connection_a_write_fails_at_once_and_never_logs_in(self) -> None:
        with self.assertRaises(hosts.HostError) as raised:
            self.host.write("ctx-00000001.json", "{}")
        self.assertEqual(str(raised.exception), "build.example: not connected")
        self.assertEqual(self.log.read_text(), "")

    def test_a_name_a_shell_could_run_is_refused(self) -> None:
        self.host.connect()
        for bad in ("x; rm -rf y", "$(id)", "a b", "../x", "a/b", "x\n", "ctx-*.json"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    self.host.write(bad, "{}")
        self.assertEqual(self.logged("RUN"), 1)  # the connect only
        self.assertEqual(os.listdir(self.remote_store), [])

    def test_dot_and_dotdot_file_operations_are_refused(self) -> None:
        self.host.connect()
        parent_before = sorted(os.listdir(self.remote_store.parent))
        ops_list = [
            ("write", lambda n: self.host.write(n, "{}")),
            ("read", lambda n: self.host.read(n)),
            ("read_many", lambda n: self.host.read_many(n)),
            ("delete", lambda n: self.host.delete(n)),
        ]
        for bad in (".", ".."):
            for op_name, call in ops_list:
                with self.subTest(op=op_name, name=bad):
                    try:
                        call(bad)
                    except ValueError:
                        pass
                    except Exception as exc:
                        self.fail(
                            "L-020: Ssh file op accepted dot directory name"
                            f" ({op_name}({bad!r}) raised {type(exc).__name__}: {exc})"
                        )
                    else:
                        self.fail(
                            "L-020: Ssh file op accepted dot directory name"
                            f" ({op_name}({bad!r}) succeeded without ValueError)"
                        )
        self.assertEqual(
            self.logged("RUN"),
            1,
            "L-020: Ssh file op invoked ssh for dot directory name",
        )
        self.assertEqual(
            sorted(os.listdir(self.remote_store.parent)),
            parent_before,
            "L-020: Ssh.write created a file in the store parent directory",
        )
        self.assertEqual(
            os.listdir(self.remote_store),
            [],
            "L-020: Ssh file op modified the remote store directory",
        )

    def test_the_store_saves_and_loads_a_context_there_in_the_same_text_as_here(self) -> None:
        ctx = ops.new_context("api")
        ops.add_window(ctx, "w", "/tmp")
        self.host.connect()
        storage.save(ctx, self.host)
        self.assertEqual(storage.load(ctx.id, self.host), ctx)
        storage.save(ctx)  # on this machine
        here = pathlib.Path(self._tmp.name) / f"{ctx.id}.json"
        self.assertEqual((self.remote_store / f"{ctx.id}.json").read_bytes(), here.read_bytes())

    def test_the_scripts_survive_any_login_shell(self) -> None:
        # They are sent inside single quotes. A quote would end them; fish also reads \\ inside them.
        for script in (hosts._IMPORT_SCRIPT, hosts._WRITE_SCRIPT, hosts._ZMX_CHECK_SCRIPT):
            self.assertNotIn("'", script)
            self.assertNotIn("\\", script)

    def test_a_host_that_allows_no_more_sessions_says_so(self) -> None:
        refused = subprocess.CompletedProcess(
            [], 255, stdout=b"",
            stderr=b"mux_client_request_session: session request failed: Session open refused by peer\n"
                   b"banner exchange: Connection to UNKNOWN port 65535: Broken pipe\n",
        )
        with mock.patch.object(hosts.subprocess, "run", return_value=refused), \
                mock.patch.object(hosts.Ssh, "connected", return_value=True):
            with self.assertRaises(hosts.HostError) as raised:
                self.host.read_many("ctx-*.json")
        self.assertIn("allows no more sessions", str(raised.exception))
        self.assertNotIn("UNKNOWN port", str(raised.exception))


class RemoteZmxTests(_SshTest):
    """Which zmx runs on another machine (config.json), and the check that it can run there."""

    def test_the_machine_is_the_host_part_of_the_address(self) -> None:
        self.assertEqual(hosts.Ssh("me@build.example").machine, "build.example")
        self.assertEqual(hosts.Ssh("build.example").machine, "build.example")
        self.assertEqual(hosts.Ssh("alias").machine, "alias")

    def test_config_names_zmx_by_machine_then_default_then_plain_zmx(self) -> None:
        user_at = hosts.Ssh("me@build.example")
        self.use_config({"zmxPath": {"default": "/default/zmx", "hosts": {"build.example": "~/opt/bin/zmx", "other": "/other/zmx"}}})
        self.assertEqual(user_at._zmx_word(), '"$HOME/opt/bin/zmx"')
        self.assertEqual(hosts.Ssh("elsewhere.example")._zmx_word(), '"/default/zmx"')
        self.use_config({"zmxPath": {"hosts": {"other": "/other/zmx"}}})
        self.assertEqual(user_at._zmx_word(), '"zmx"')
        self.use_config({})
        self.assertEqual(user_at._zmx_word(), '"zmx"')

    def test_this_machine_s_own_name_is_not_used_for_another_machine(self) -> None:
        self.use_config({"zmxPath": {"hosts": {"this-machine": "/mine/zmx", "build.example": "/theirs/zmx"}}})
        with mock.patch.object(hosts.socket, "gethostname", return_value="this-machine"):
            self.assertEqual(self.host._zmx_word(), '"/theirs/zmx"')

    def test_a_zmx_that_can_run_there_passes_under_every_login_shell(self) -> None:
        full = self.remote_program("somewhere/zmx")
        self.remote_program("opt/bin/zmx")
        on_path = self.remote_program("bin dir/zmx").parent
        self.host.connect()
        for shell in ("sh", "bash", "zsh", "fish", "dash"):
            with self.subTest(shell=shell):
                if not shutil.which(shell):
                    self.skipTest(f"{shell} is not installed")
                with mock.patch.dict(os.environ, {"FAKE_SSH_SHELL": shutil.which(shell)}):
                    self.use_config({"zmxPath": {"default": str(full)}})
                    self.host.check_zmx()
                    self.use_config({"zmxPath": {"hosts": {"build.example": "~/opt/bin/zmx"}}})  # ~ is the home THERE
                    self.host.check_zmx()
                    self.use_config({})
                    with mock.patch.dict(os.environ, {"FAKE_SSH_REMOTE_PATH": f"{on_path}:/usr/bin:/bin"}):
                        self.host.check_zmx()

    def test_the_check_is_one_question_to_the_host(self) -> None:
        self.use_config({"zmxPath": {"default": str(self.remote_program("zmx"))}})
        self.host.connect()
        before = self.logged("RUN")
        self.host.check_zmx()
        self.assertEqual(self.logged("RUN") - before, 1)

    def test_a_named_zmx_that_is_not_a_program_there_says_where_to_name_it(self) -> None:
        plain = pathlib.Path(os.environ["FAKE_SSH_REMOTE_HOME"]) / "plain-file"
        plain.write_text("x")
        self.host.connect()
        for path in ("/nonexistent/zmx", str(plain), os.environ["FAKE_SSH_REMOTE_HOME"], "~/absent/zmx"):
            with self.subTest(path=path):
                config = self.use_config({"zmxPath": {"hosts": {"build.example": path}}})
                with self.assertRaises(hosts.HostError) as raised:
                    self.host.check_zmx()
                message = str(raised.exception)
                self.assertTrue(message.startswith(f"build.example: {path} is not a program there."), message)
                self.assertIn(str(config), message)
                self.assertIn('"build.example"', message)

    def test_shell_builtin_or_keyword_is_not_accepted_as_zmx(self) -> None:
        self.host.connect()
        with mock.patch.dict(os.environ, {"FAKE_SSH_REMOTE_PATH": "/usr/bin:/bin"}):
            for name in (".", "cd", "if"):
                with self.subTest(name=name):
                    config = self.use_config({"zmxPath": {"hosts": {"build.example": name}}})
                    with self.assertRaises(hosts.HostError, msg="L-019: check_zmx accepted shell builtin/keyword") as raised:
                        self.host.check_zmx()
                    message = str(raised.exception)
                    self.assertTrue(message.startswith(f"build.example: {name} is not a program there."), message)
                    self.assertIn(str(config), message)
                    self.assertIn('"build.example"', message)

    def test_no_zmx_on_the_path_a_command_gets_there_says_where_to_name_it(self) -> None:
        config = self.use_config({})
        self.host.connect()
        with mock.patch.dict(os.environ, {"FAKE_SSH_REMOTE_PATH": "/usr/bin:/bin"}):
            with self.assertRaises(hosts.HostError) as raised:
                self.host.check_zmx()
        message = str(raised.exception)
        self.assertTrue(message.startswith("build.example: zmx is not on the PATH that a command gets there."), message)
        self.assertIn(str(config), message)

    def test_a_path_the_remote_shells_could_misread_is_refused_before_anything_is_sent(self) -> None:
        self.host.connect()
        before = self.log.read_text()
        for path in ("bin/zmx", "./zmx", "~other/zmx", "-c", "-zmx", "/x'y/zmx", '/x"y/zmx', "/x$(id)/zmx", "/x`id`/zmx", "/x\\y/zmx", "/x\ny/zmx"):
            with self.subTest(path=path):
                config = self.use_config({"zmxPath": {"default": path}})
                for use in (self.host.check_zmx, lambda: self.host.attach_command("win-11111111", None)):
                    with self.assertRaises(hosts.HostError) as raised:
                        use()
                    self.assertTrue(str(raised.exception).startswith(f"{config} names "), str(raised.exception))
        self.assertEqual(self.log.read_text(), before)

    def test_a_damaged_config_file_is_an_error_that_names_it(self) -> None:
        config = pathlib.Path(self._base.name) / "config.json"
        config.write_text("{ truncated")
        self.host.connect()
        with mock.patch.object(hosts, "CONFIG_FILE", config):
            with self.assertRaises(hosts.HostError) as raised:
                self.host.check_zmx()
        self.assertTrue(str(raised.exception).startswith(f"{config}: JSONDecodeError"))

    def test_without_a_connection_the_check_fails_at_once_and_never_logs_in(self) -> None:
        with self.assertRaises(hosts.HostError) as raised:
            self.host.check_zmx()
        self.assertEqual(str(raised.exception), "build.example: not connected")
        self.assertEqual(self.log.read_text(), "")

    def test_a_reply_that_makes_no_sense_is_a_host_error(self) -> None:
        for reply in (b"", b"found\n", b"Welcome!\n"):
            with mock.patch.object(hosts.Ssh, "_run", return_value=reply):
                with self.assertRaises(hosts.HostError) as raised:
                    self.host.check_zmx()
            self.assertEqual(str(raised.exception), "build.example: the reply was not in the expected form")

    def test_what_the_login_shell_prints_first_does_not_confuse_the_check(self) -> None:
        self.host.connect()
        self.use_config({"zmxPath": {"default": str(self.remote_program("zmx"))}})
        with mock.patch.dict(os.environ, {"FAKE_SSH_BANNER": "zmx-missing\n"}):
            self.host.check_zmx()  # the answer is the last line
        self.use_config({"zmxPath": {"default": "/nonexistent/zmx"}})
        with mock.patch.dict(os.environ, {"FAKE_SSH_BANNER": "zmx-found\n"}):
            with self.assertRaises(hosts.HostError) as raised:
                self.host.check_zmx()
        self.assertIn("is not a program there", str(raised.exception))


class AttachCommandTests(_SshTest):
    """What a kitty window runs to attach to a zmx session on another machine."""

    def setUp(self) -> None:
        super().setUp()
        # A stand-in zmx on the "other machine" that says what it was asked and where it was started.
        self.zmx = self.remote_program("opt/bin/zmx", 'echo "$1 $2 in $(pwd -P)"')
        self.use_config({"zmxPath": {"hosts": {"build.example": "~/opt/bin/zmx"}}})
        self.home = os.path.realpath(os.environ["FAKE_SSH_REMOTE_HOME"])

    def run_attach(self, cwd: str | None) -> subprocess.CompletedProcess:
        """Run the ssh command that attaches. What a window does around it: LostConnectionTests."""
        argv = self.host._attach_argv("win-11111111", cwd)
        return subprocess.run(argv, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=30)

    def test_it_asks_for_a_terminal_and_cannot_log_in_by_itself(self) -> None:
        argv, start_in = self.host.attach_command("win-11111111", "/some/where")
        self.assertIsNone(start_in)  # the directory is on the other machine: kitty must not look for it here
        dashes = argv.index("--")
        self.assertIn("-t", argv[:dashes])
        options = [argv[i + 1] for i, word in enumerate(argv[:dashes]) if word == "-o"]
        self.assertEqual(
            sorted(options),
            sorted([self.host._control_path_option(), "ControlMaster=no", "BatchMode=yes", "ProxyCommand=false"]),
        )
        self.assertEqual(argv[dashes + 1], "build.example")
        self.assertEqual(len(argv), dashes + 3)  # the address, then the whole command as ONE word
        self.assertTrue(argv[-1].startswith("sh -c '"))
        self.assertNotRegex(argv[-1], r"\\[\\']")  # fish reads these two inside single quotes

    def test_on_this_machine_it_is_the_zmx_command_and_kitty_starts_it_in_the_directory(self) -> None:
        with mock.patch.object(hosts.Local, "zmx_argv", side_effect=lambda *args: ["/here/zmx", *args]):
            self.assertEqual(
                hosts.LOCAL.attach_command("win-11111111", "/some/where"),
                (["/here/zmx", "attach", "win-11111111", *hosts.session_command("win-11111111")], "/some/where"),
            )
        self.assertIsNone(hosts.LOCAL.address)
        self.assertEqual(self.host.address, "build.example")

    def test_it_attaches_in_the_window_s_directory_under_every_login_shell(self) -> None:
        there = pathlib.Path(self.home) / "src dir" / "caf\u00e9"
        there.mkdir(parents=True)
        self.host.connect()
        for shell in ("sh", "bash", "zsh", "fish", "dash"):
            with self.subTest(shell=shell):
                if not shutil.which(shell):
                    self.skipTest(f"{shell} is not installed")
                with mock.patch.dict(os.environ, {"FAKE_SSH_SHELL": shutil.which(shell)}):
                    done = self.run_attach(str(there))
                    self.assertEqual((done.returncode, done.stdout), (0, f"attach win-11111111 in {there}\n"), done.stderr)
                    done = self.run_attach(None)
                    self.assertEqual(done.stdout, f"attach win-11111111 in {self.home}\n", done.stderr)

    def test_what_the_session_runs_arrives_unchanged_under_every_login_shell(self) -> None:
        self.remote_program("opt/bin/zmx", "printf '%s\\0' \"$@\"")
        self.host.connect()
        for shell in ("sh", "bash", "zsh", "fish", "dash"):
            with self.subTest(shell=shell):
                if not shutil.which(shell):
                    self.skipTest(f"{shell} is not installed")
                with mock.patch.dict(os.environ, {"FAKE_SSH_SHELL": shutil.which(shell)}):
                    done = self.run_attach(None)
                self.assertEqual(done.stdout.split("\0")[:-1], ["attach", "win-11111111", *hosts.session_command("win-11111111")])

    def test_a_directory_that_is_not_there_starts_the_session_in_the_home_directory(self) -> None:
        self.host.connect()
        done = self.run_attach("/nonexistent/dir")
        self.assertEqual((done.returncode, done.stdout, done.stderr), (0, f"attach win-11111111 in {self.home}\n", ""))

    def test_a_directory_name_a_shell_could_run_is_left_out(self) -> None:
        self.host.connect()
        marker = pathlib.Path(self.home) / "RAN"
        for cwd in (f"/tmp/$(touch {marker})", f"/tmp/`touch {marker}`", f'/tmp/"; touch {marker}; "', f"/tmp/'; touch {marker}; '", "/tmp/a\nb",
                    "-", "-L", "relative/dir", "~/dir"):
            with self.subTest(cwd=cwd):
                argv, _ = self.host.attach_command("win-11111111", cwd)
                self.assertNotIn("cd ", argv[-1])
                done = self.run_attach(cwd)
                self.assertEqual(done.stdout, f"attach win-11111111 in {self.home}\n", done.stderr)
                self.assertFalse(marker.exists())

    def test_a_session_name_a_shell_could_run_is_refused(self) -> None:
        for bad in ("win-1; id", "$(id)", "a b", "", "win\n", "-win", "--"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    self.host.attach_command(bad, None)

    def test_without_a_connection_the_ssh_that_attaches_ends_at_once_with_255_and_does_not_log_in(self) -> None:
        done = self.run_attach(None)
        self.assertEqual((done.returncode, done.stdout), (255, ""))  # 255: what a window takes for a lost connection
        self.assertEqual(self.log.read_text(), "")


class RemoteContextTests(_SshTest):
    """Opening and creating a context that lives on another machine."""

    def setUp(self) -> None:
        super().setUp()
        self.host.connect()

    def state(self, *windows: dict) -> list:
        return [{"id": 1, "tabs": [{"id": 2, "windows": list(windows)}]}]

    def launches(self, fake: "FakeKitty") -> list[list[str]]:
        return [c for c in fake.calls if c[0] == "launch"]

    def test_its_windows_attach_over_ssh_and_carry_the_host(self) -> None:
        ctx = self.remote_context("api")
        win = ctx.tabs[0].windows[0]  # its cwd is /tmp, which exists on this machine too
        fake = FakeKitty(self.state({"id": 5, "user_vars": {}}))
        with mock.patch.object(kr, "_run", side_effect=fake):
            self.assertEqual(kr.open_context(ctx, anchor=5, host=self.host), "opened")
        (launch,) = self.launches(fake)
        variables = [launch[i + 1] for i, word in enumerate(launch) if word == "--var"]
        self.assertEqual(
            sorted(variables), sorted([f"kitty_context={ctx.id}", f"kitty_window={win.id}", "kitty_host=build.example"])
        )
        self.assertNotIn("--cwd", launch)  # the directory is looked for on the other machine, by the command
        command, _ = self.host.attach_command(win.id, win.cwd)
        self.assertEqual(launch[-len(command):], command)

    def test_it_is_saved_on_its_machine_and_nothing_about_it_is_kept_here(self) -> None:
        ctx = self.remote_context("api")
        fake = FakeKitty(self.state({"id": 5, "user_vars": {}}))
        with mock.patch.object(kr, "_run", side_effect=fake):
            kr.open_context(ctx, anchor=5, host=self.host)
        stored = storage.load(ctx.id, self.host)
        self.assertEqual([w.state for t in stored.tabs for w in t.windows], [STATE_OPEN])
        self.assertEqual(os.listdir(self._tmp.name), [])  # no file here, and not in the list for startup restore

    def test_a_context_on_this_machine_is_opened_as_before(self) -> None:
        ctx = ops.new_context("here")
        ops.add_window(ctx, "w", None)
        storage.save(ctx)
        before = self.log.read_text()
        fake = FakeKitty(self.state({"id": 5, "user_vars": {}}))
        with mock.patch.object(kr, "_run", side_effect=fake):
            kr.open_context(ctx, anchor=5)
        (launch,) = self.launches(fake)
        self.assertFalse([word for word in launch if word.startswith("kitty_host=")])
        command, _ = hosts.LOCAL.attach_command(ctx.tabs[0].windows[0].id, None)
        self.assertEqual(launch[-len(command):], command)
        self.assertEqual(storage.load_open_ids(), [ctx.id])
        self.assertEqual(self.log.read_text(), before)  # no host was asked anything

    def test_switching_away_from_it_closes_its_windows_and_asks_its_machine_nothing(self) -> None:
        there = self.remote_context("there")
        there_win = there.tabs[0].windows[0]
        # A context on this machine with the same ids must not be mistaken for it.
        storage.save(there)
        here = ops.new_context("here")
        ops.add_window(here, "w", None)
        storage.save(here)
        storage.add_open_id(there.id)  # the one here counts as open
        remote_file = (self.remote_store / f"{there.id}.json").read_bytes()
        local_twin = (pathlib.Path(self._tmp.name) / f"{there.id}.json").read_bytes()
        before = self.log.read_text()
        linked = {"kitty_context": there.id, "kitty_window": there_win.id, "kitty_host": "build.example"}
        fake = FakeKitty(self.state({"id": 5, "user_vars": linked}))
        with mock.patch.object(kr, "_run", side_effect=fake):
            self.assertEqual(kr.open_context(here, anchor=5), "opened")
        self.assertIn(["close-window", "--match", "id:5"], fake.calls)
        self.assertEqual((self.remote_store / f"{there.id}.json").read_bytes(), remote_file)
        self.assertEqual((pathlib.Path(self._tmp.name) / f"{there.id}.json").read_bytes(), local_twin)
        self.assertEqual(storage.load_open_ids(), [there.id, here.id])
        self.assertEqual(self.log.read_text(), before)

    def test_a_new_context_is_stored_on_the_machine_it_is_for(self) -> None:
        self.remote_context("one")
        self.remote_context("two")
        made = actions.create_context(None, self.host)
        self.assertEqual(made.label, "context 3")  # counted there, not here
        self.assertEqual(storage.load(made.id, self.host), made)
        self.assertEqual(os.listdir(self._tmp.name), [])
        named = actions.create_context("api", self.host)
        self.assertEqual(storage.load(named.id, self.host).label, "api")

    def test_a_failure_to_save_it_there_is_reported_and_the_window_the_user_came_from_stays(self) -> None:
        ctx = self.remote_context("api")
        fake = FakeKitty(self.state({"id": 5, "user_vars": {}}))
        self.host.disconnect()
        with mock.patch.object(kr, "_run", side_effect=fake):
            with self.assertRaises(hosts.HostError):
                kr.open_context(ctx, anchor=5, host=self.host)
        self.assertNotIn(["close-window", "--match", "id:5"], fake.calls)  # the window the user came from stays

    def test_open_context_matches_host_not_just_ctx_id(self) -> None:
        # 1) Remote context with same ctx.id is already open: opening the local twin
        # must open the local context rather than focusing the remote one.
        remote_ctx = self.remote_context("same-id")
        remote_win = remote_ctx.tabs[0].windows[0]
        local_ctx = ops.new_context("same-id-local")
        local_ctx.id = remote_ctx.id
        local_win = ops.add_window(local_ctx, "local-shell", None)
        storage.save(local_ctx)

        remote_linked = {
            "kitty_context": remote_ctx.id,
            "kitty_window": remote_win.id,
            "kitty_host": "build.example",
        }
        fake = FakeKitty([
            {"id": 1, "tabs": [{"id": 2, "windows": [{"id": 20, "user_vars": remote_linked}]}]},
            {"id": 2, "tabs": [{"id": 3, "windows": [{"id": 5, "user_vars": {}}, {"id": 8, "user_vars": {}}]}]},
        ])
        with mock.patch.object(kr, "_run", side_effect=fake):
            result = kr.open_context(local_ctx, anchor=5, close_window=8, host=hosts.LOCAL)
        self.assertEqual(
            result,
            "opened",
            "L-010: open_context focused remote twin instead of local",
        )
        launches = self.launches(fake)
        self.assertEqual(len(launches), 1)
        self.assertIn(f"kitty_context={local_ctx.id}", launches[0])
        self.assertIn(f"kitty_window={local_win.id}", launches[0])
        self.assertFalse([word for word in launches[0] if word.startswith("kitty_host=")])
        self.assertFalse([c for c in fake.calls if c[0] == "focus-window"])

        # 2) Conversely, local context with same ctx.id is open in OS window 1:
        # opening the remote twin from that anchor must switch away from the local
        # context and open the remote one (with kitty_host=build.example).
        local_linked = {
            "kitty_context": local_ctx.id,
            "kitty_window": local_win.id,
        }
        fake_remote = FakeKitty([
            {"id": 1, "tabs": [{"id": 2, "windows": [{"id": 30, "user_vars": local_linked}]}]},
        ])
        with mock.patch.object(kr, "_run", side_effect=fake_remote):
            result_remote = kr.open_context(remote_ctx, anchor=30, host=self.host)
        self.assertEqual(
            result_remote,
            "opened",
            "L-010: open_context focused local twin instead of remote",
        )
        remote_launches = self.launches(fake_remote)
        self.assertEqual(len(remote_launches), 1)
        self.assertIn(f"kitty_context={remote_ctx.id}", remote_launches[0])
        self.assertIn("kitty_host=build.example", remote_launches[0])
        self.assertIn(["close-window", "--match", "id:30"], fake_remote.calls)
        self.assertNotIn(local_ctx.id, storage.load_open_ids())

        # 3) Both local and remote twins are open in separate OS windows: focusing either
        # context must target that machine's window (id 20 for remote, id 30 for local)
        # and never emit an unscoped var:kitty_context=<ctx.id> match.
        both_state = [
            {"id": 1, "tabs": [{"id": 2, "windows": [{"id": 30, "user_vars": local_linked}]}]},
            {"id": 2, "tabs": [{"id": 3, "windows": [{"id": 20, "user_vars": remote_linked}]}]},
        ]
        fake_focus_remote = FakeKitty(both_state)
        with mock.patch.object(kr, "_run", side_effect=fake_focus_remote):
            result_focus = kr.open_context(remote_ctx, anchor=30, host=self.host)
        self.assertEqual(result_focus, "focused")
        focus_calls = [c for c in fake_focus_remote.calls if c[0] == "focus-window"]
        self.assertEqual(len(focus_calls), 1)
        match_expr = focus_calls[0][focus_calls[0].index("--match") + 1]
        self.assertNotEqual(
            match_expr,
            f"var:kitty_context={remote_ctx.id}",
            "L-010: focus-window match omitted host or window scoping",
        )
        self.assertTrue(
            match_expr == "id:20" or "kitty_host=build.example" in match_expr,
            "L-010: focus-window did not target remote twin",
        )

        fake_focus_local = FakeKitty(both_state)
        with mock.patch.object(kr, "_run", side_effect=fake_focus_local):
            result_focus_local = kr.open_context(local_ctx, anchor=20, host=hosts.LOCAL)
        self.assertEqual(result_focus_local, "focused")
        local_focus_calls = [c for c in fake_focus_local.calls if c[0] == "focus-window"]
        self.assertEqual(len(local_focus_calls), 1)
        local_match_expr = local_focus_calls[0][local_focus_calls[0].index("--match") + 1]
        self.assertNotEqual(
            local_match_expr,
            f"var:kitty_context={local_ctx.id}",
            "L-010: local focus-window match omitted host or window scoping",
        )
        self.assertTrue(
            local_match_expr == "id:30" or "not var:kitty_host" in local_match_expr,
            "L-010: focus-window did not target local twin",
        )

        # 4) Switching away from a local context in OS window 1 while its remote twin
        # with the same ctx.id is open in OS window 2 must still remove the local ctx.id
        # from _open.json and leave the remote twin untouched.
        other_local = ops.new_context("other-local")
        ops.add_window(other_local, "w", None)
        storage.save(other_local)
        storage.add_open_id(local_ctx.id)
        fake_switch = FakeKitty([
            {"id": 1, "tabs": [{"id": 2, "windows": [{"id": 30, "user_vars": local_linked}]}]},
            {"id": 2, "tabs": [{"id": 3, "windows": [{"id": 20, "user_vars": remote_linked}]}]},
        ])
        with mock.patch.object(kr, "_run", side_effect=fake_switch):
            self.assertEqual(kr.open_context(other_local, anchor=30), "opened")
        self.assertIn(["close-window", "--match", "id:30"], fake_switch.calls)
        self.assertNotIn(["close-window", "--match", "id:20"], fake_switch.calls)
        self.assertNotIn(
            local_ctx.id,
            storage.load_open_ids(),
            "L-010: remote twin kept closed local ctx in _open.json",
        )
        self.assertIn(other_local.id, storage.load_open_ids())

        # 5) Switching away from a local context when a remote twin window with the
        # same ctx.id happens to be in the same OS window must only close the local
        # context's windows and not close the remote twin window.
        fake_same_osw = FakeKitty([
            {
                "id": 1,
                "tabs": [
                    {
                        "id": 2,
                        "windows": [
                            {"id": 30, "user_vars": local_linked},
                            {"id": 20, "user_vars": remote_linked},
                        ],
                    }
                ],
            }
        ])
        with mock.patch.object(kr, "_run", side_effect=fake_same_osw):
            self.assertEqual(kr.open_context(other_local, anchor=30), "opened")
        self.assertIn(["close-window", "--match", "id:30"], fake_same_osw.calls)
        self.assertNotIn(
            ["close-window", "--match", "id:20"],
            fake_same_osw.calls,
            "L-010: switching local ctx closed remote twin in same OS window",
        )


class RemoteWindowKeysTests(_StoreTest):
    """The keys bound to kittens, pressed in a window whose context is on another machine.

    kitty must not wait for another machine. So inside kitty a key only starts a background
    process (context_action.py) and returns. It must not act on a context of this
    machine that happens to have the same ids.
    """

    def setUp(self) -> None:
        super().setUp()
        self.ctx = ops.new_context("twin")
        self.win = ops.add_window(self.ctx, "editor", None)
        storage.save(self.ctx)  # on this machine, with the ids the remote window carries
        linked = {"kitty_context": self.ctx.id, "kitty_window": self.win.id, "kitty_host": "build.example"}
        self.state = [{"id": 1, "tabs": [{"id": 2, "title": "shell", "windows": [{"id": 5, "user_vars": linked}]}]}]
        self.before = (pathlib.Path(self._tmp.name) / f"{self.ctx.id}.json").read_bytes()

    def boss(self) -> "FakeBoss":
        boss = FakeBoss(FakeKitty(self.state), window_ids=(5,))
        boss.window_id_map[5] = types.SimpleNamespace(user_vars=self.state[0]["tabs"][0]["windows"][0]["user_vars"])
        return boss

    def press(self, kitten: str, *args: str, answer: str | None = None) -> "FakeBoss":
        boss = self.boss()
        with mock.patch.object(sys, "stderr", new_callable=io.StringIO), \
                mock.patch.object(actions.subprocess, "run") as run, \
                mock.patch.object(hosts.subprocess, "run") as ssh:
            load_kitten(kitten)["handle_result"]([kitten, *args], answer, 5, boss)
        run.assert_not_called()  # no zmx was run inside kitty
        ssh.assert_not_called()  # and kitty did not wait for the other machine
        return boss

    def unchanged(self) -> bool:
        return (pathlib.Path(self._tmp.name) / f"{self.ctx.id}.json").read_bytes() == self.before

    def started(self, boss: "FakeBoss") -> list:
        """What the one command kitty was given starts in the background: [title, action, arguments...]."""
        (call,) = boss.fake.calls
        self.assertEqual(call[:3], ["launch", "--type=background", "--allow-remote-control"])
        self.assertEqual(call[3:5], [kc.kitty_bin(), "+launch"])
        self.assertEqual(call[5], os.path.join(kr.config_dir(), "context_action.py"))
        self.assertEqual(len(call), 7)  # the whole request is ONE word
        return json.loads(call[6])

    def test_each_key_starts_its_action_in_the_background_and_does_nothing_else(self) -> None:
        cases = (
            ("new_window.py", (), None, ["New context window", "new_window", 5, "tab"]),
            ("new_window.py", ("vsplit",), None, ["New context window", "new_window", 5, "vsplit"]),
            ("new_window.py", ("hsplit",), None, ["New context window", "new_window", 5, "hsplit"]),
            ("window_kill.py", (), None, ["Kill window", "kill_window", 5]),
            ("context_tab_rename.py", (), "new \"name\" $HOME", ["Rename tab", "rename_tab", 5, "new \"name\" $HOME"]),
            ("context_rename.py", (), "caf\u00e9 one", ["Rename context", "rename_context", 5, "caf\u00e9 one"]),
        )
        for kitten, args, answer, request in cases:
            with self.subTest(kitten=kitten, args=args):
                boss = self.press(kitten, *args, answer=answer)
                self.assertEqual(boss.errors, [])
                self.assertEqual(self.started(boss), request)
                self.assertTrue(self.unchanged())

    def test_every_action_a_key_asks_for_is_one_the_background_program_knows(self) -> None:
        program = load_kitten("context_action.py")
        asked = set()
        for kitten, args, answer in (("new_window.py", (), None), ("window_kill.py", (), None),
                                     ("context_tab_rename.py", (), "x"), ("context_rename.py", (), "x")):
            asked.add(self.started(self.press(kitten, *args, answer=answer))[1])
        self.assertEqual(asked | {"mark_closed"}, set(program["ACTIONS"]))

    def test_a_blank_name_starts_nothing(self) -> None:
        for kitten in ("context_tab_rename.py", "context_rename.py"):
            self.assertEqual(self.press(kitten, answer="").fake.calls, [])

    def test_a_background_process_that_cannot_be_started_is_reported(self) -> None:
        boss = self.boss()
        boss.call_remote_control = mock.Mock(side_effect=ValueError("no such program"))
        with mock.patch.object(sys, "stderr", new_callable=io.StringIO):
            load_kitten("window_kill.py")["handle_result"](["window_kill.py"], None, 5, boss)
        self.assertEqual(len(boss.errors), 1)
        self.assertIn("no such program", boss.errors[0][1])

    def test_inside_kitty_an_action_for_another_machine_is_refused(self) -> None:
        # The picker's menu and the key kittens share these functions. If one of them ever ran
        # for a remote window inside kitty, it would freeze kitty while the other machine answers.
        boss = self.boss()
        for action in (lambda: actions.new_window(5), lambda: actions.kill_window(5), lambda: actions.rename_tab(5, "x"),
                       lambda: actions.rename_window_context(5, "x")):
            with kr.inside_kitty(boss, 5), mock.patch.object(hosts.subprocess, "run") as ssh:
                with self.assertRaises(RuntimeError) as raised:
                    action()
            self.assertIn("build.example", str(raised.exception))
            self.assertIn("background", str(raised.exception))
            ssh.assert_not_called()
        self.assertTrue(self.unchanged())

    def test_closing_the_context_s_windows_closes_them_and_changes_nothing_here(self) -> None:
        boss = self.press("close_context_window.py")
        self.assertEqual(boss.errors, [])
        self.assertIn(["close-window", "--match", "id:5"], boss.fake.calls)
        self.assertFalse([c for c in boss.fake.calls if c[0] == "launch"])  # the watcher records each close
        self.assertTrue(self.unchanged())  # the context here with the same ids is not marked detached

    def test_when_such_a_window_closes_the_watcher_has_it_recorded_in_the_background(self) -> None:
        watcher = load_kitten("context_watcher.py")
        ops.set_state(self.ctx, self.win.id, STATE_OPEN)
        storage.save(self.ctx)
        boss = self.boss()
        remote_window = types.SimpleNamespace(user_vars=self.state[0]["tabs"][0]["windows"][0]["user_vars"])
        with mock.patch.object(hosts.subprocess, "run") as ssh:
            watcher["on_close"](boss, remote_window, {})
        ssh.assert_not_called()
        (call,) = boss.fake.calls
        # No grant: recording a close needs no control over kitty, and a failure opens no error window.
        self.assertEqual(call[:2], ["launch", "--type=background"])
        self.assertNotIn("--allow-remote-control", call)
        self.assertEqual(json.loads(call[-1]), ["", "mark_closed", self.ctx.id, self.win.id, "build.example", False])
        self.assertEqual(storage.load(self.ctx.id).tabs[0].windows[0].state, STATE_OPEN)  # nothing recorded here
        local_window = types.SimpleNamespace(user_vars={"kitty_context": self.ctx.id, "kitty_window": self.win.id})
        watcher["on_close"](boss, local_window, {})
        self.assertEqual(len(boss.fake.calls), 1)  # a window of this machine is recorded at once, as before
        self.assertEqual(storage.load(self.ctx.id).tabs[0].windows[0].state, STATE_DETACHED)

    def test_when_the_shell_of_such_a_window_was_left_it_is_removed_there(self) -> None:
        watcher = load_kitten("context_watcher.py")
        boss = self.boss()
        linked = {**self.state[0]["tabs"][0]["windows"][0]["user_vars"], "kitty_exited": self.win.id}
        watcher["on_close"](boss, types.SimpleNamespace(user_vars=linked), {})
        (call,) = boss.fake.calls
        self.assertEqual(json.loads(call[-1]), ["", "mark_closed", self.ctx.id, self.win.id, "build.example", True])

    def test_a_watcher_that_cannot_start_the_background_process_does_not_break_the_window(self) -> None:
        watcher = load_kitten("context_watcher.py")
        boss = self.boss()
        boss.call_remote_control = mock.Mock(side_effect=ValueError("boom"))
        remote_window = types.SimpleNamespace(user_vars=self.state[0]["tabs"][0]["windows"][0]["user_vars"])
        with mock.patch.object(sys, "stderr", new_callable=io.StringIO) as err:
            watcher["on_close"](boss, remote_window, {})  # must not raise
        self.assertIn("boom", err.getvalue())

    def test_the_same_keys_still_work_in_a_window_of_this_machine(self) -> None:
        del self.state[0]["tabs"][0]["windows"][0]["user_vars"]["kitty_host"]
        boss = self.boss()
        load_kitten("new_window.py")["handle_result"](["new_window.py", "vsplit"], None, 5, boss)
        self.assertEqual(boss.errors, [])
        self.assertFalse([c for c in boss.fake.calls if "--type=background" in c])
        self.assertEqual(len(storage.load(self.ctx.id).tabs[0].windows), 2)


class BackgroundActionTests(_SshTest):
    """context_action.py: what the background process does for a window of a remote context."""

    def setUp(self) -> None:
        super().setUp()
        self.host.connect()
        self.zmx = self.remote_program("opt/bin/zmx", f'echo "$*" >> "{self._base.name}/zmx_calls"')
        self.use_config({"zmxPath": {"hosts": {"build.example": "~/opt/bin/zmx"}}})
        self.program = load_kitten("context_action.py")
        self.ctx = self.remote_context("api")
        self.win = self.ctx.tabs[0].windows[0]  # its cwd is /tmp
        linked = {"kitty_context": self.ctx.id, "kitty_window": self.win.id, "kitty_host": "build.example"}
        self.fake = FakeKitty([{"id": 1, "tabs": [{"id": 2, "title": "w", "windows": [{"id": 5, "user_vars": linked}]}]}])

    def run_action(self, *request: object) -> int:
        with mock.patch.object(kr, "_run", side_effect=self.fake), \
                mock.patch.object(sys, "stderr", new_callable=io.StringIO) as err:
            code = self.program["main"]([json.dumps(list(request))])
        self.printed = err.getvalue()
        return code

    def stored(self) -> Context:
        return storage.load(self.ctx.id, self.host)

    def zmx_calls(self) -> list[str]:
        calls = pathlib.Path(self._base.name) / "zmx_calls"
        return calls.read_text().splitlines() if calls.exists() else []

    def launches(self) -> list[list[str]]:
        return [c for c in self.fake.calls if c[0] == "launch"]

    def test_a_split_is_recorded_on_the_other_machine_and_opened_beside_its_source(self) -> None:
        self.assertEqual(self.run_action("New context window", "new_window", 5, "vsplit"), 0)
        tab = self.stored().tabs[0]
        self.assertEqual(len(tab.windows), 2)
        new = tab.windows[1]
        self.assertEqual((new.placement, new.cwd, new.state), ("vsplit", "/tmp", STATE_OPEN))  # the source window's directory
        (launch,) = self.launches()
        self.assertEqual(launch[1], "--type=window")
        self.assertEqual(launch[launch.index("--match") + 1], "window_id:5")
        self.assertEqual(launch[launch.index("--location") + 1], "vsplit")
        self.assertIn("kitty_host=build.example", launch)
        self.assertIn(f"kitty_window={new.id}", launch)
        self.assertNotIn("--cwd", launch)
        command, _ = self.host.attach_command(new.id, "/tmp")
        self.assertEqual(launch[-len(command):], command)
        self.assertEqual(os.listdir(self._tmp.name), [])  # nothing is kept on this machine

    def test_a_new_tab_is_a_tab_of_its_own_there(self) -> None:
        self.assertEqual(self.run_action("New context window", "new_window", 5, "tab"), 0)
        ctx = self.stored()
        self.assertEqual([len(t.windows) for t in ctx.tabs], [1, 1])
        (launch,) = self.launches()
        self.assertEqual(launch[1], "--type=tab")
        self.assertIn(f"kitty_window={ctx.tabs[1].windows[0].id}", launch)
        self.assertIn("kitty_host=build.example", launch)
        command, _ = self.host.attach_command(ctx.tabs[1].windows[0].id, "/tmp")
        self.assertEqual(launch[-len(command):], command)

    def test_killing_a_window_ends_its_session_there_and_closes_it(self) -> None:
        self.assertEqual(self.run_action("Kill window", "kill_window", 5), 0)
        self.assertEqual(self.stored().tabs, [])
        self.assertEqual(self.zmx_calls(), [f"kill {self.win.id}"])
        self.assertEqual(self.fake.calls[-1], ["close-window", "--match", "id:5"])

    def test_renaming_a_tab_is_recorded_there_and_shown_here(self) -> None:
        self.assertEqual(self.run_action("Rename tab", "rename_tab", 5, "caf\u00e9 \"one\""), 0)
        self.assertEqual(self.stored().tabs[0].label, "caf\u00e9 \"one\"")
        self.assertIn(["set-tab-title", "--match", "window_id:5", "caf\u00e9 \"one\""], self.fake.calls)

    def test_renaming_the_context_is_recorded_there(self) -> None:
        self.assertEqual(self.run_action("Rename context", "rename_context", 5, "billing"), 0)
        self.assertEqual(self.stored().label, "billing")

    def test_a_closed_window_is_marked_detached_there(self) -> None:
        ops.set_state(self.ctx, self.win.id, STATE_OPEN)
        storage.save(self.ctx, self.host)
        self.assertEqual(self.run_action("", "mark_closed", self.ctx.id, self.win.id, "build.example", False), 0)
        self.assertEqual(self.stored().tabs[0].windows[0].state, STATE_DETACHED)
        self.assertEqual(self.fake.calls, [])  # it needs nothing from kitty

    def test_a_failure_is_shown_in_kitty_s_error_window_and_printed(self) -> None:
        self.host.disconnect()
        self.assertEqual(self.run_action("Kill window", "kill_window", 5), 1)
        self.assertEqual(self.fake.calls[-1], ["action", "show_error 'Kill window' 'build.example: not connected'"])
        self.assertIn("Kill window: build.example: not connected", self.printed)
        self.assertNotIn(["close-window", "--match", "id:5"], self.fake.calls)  # the window is left as it was
        self.assertEqual(self.logged("LOGIN"), 1)  # it did not log in by itself

    def test_a_failure_without_a_title_is_only_printed(self) -> None:
        self.host.disconnect()
        self.assertEqual(self.run_action("", "mark_closed", self.ctx.id, self.win.id, "build.example", False), 1)
        self.assertEqual(self.fake.calls, [])
        self.assertIn("mark_closed: build.example: not connected", self.printed)

    def test_a_request_that_is_not_one_is_printed_and_nothing_is_done(self) -> None:
        cases = ([], ["{ not json"], ['"new_window"'], ["7"], ['["only a title"]'], ['[7, "kill_window", 5]'],
                 ['["Kill window", 7, 5]'], ['{"title": "x"}'], ['["Kill window", "format_disk", 5]'])
        for args in cases:
            with self.subTest(args=args):
                with mock.patch.object(kr, "_run", side_effect=self.fake), \
                        mock.patch.object(sys, "stderr", new_callable=io.StringIO) as err:
                    self.assertEqual(self.program["main"](list(args)), 1)
                self.assertIn("not a request", err.getvalue())
                self.assertEqual(self.fake.calls, [])  # kitty was not touched, and no error window: there is no title to trust
        self.assertEqual(self.stored(), self.ctx)

    def test_a_wrong_number_of_arguments_is_a_failure_that_is_shown(self) -> None:
        self.assertEqual(self.run_action("Rename tab", "rename_tab", 5), 1)  # no name
        self.assertEqual(self.fake.calls[-1][0], "action")
        self.assertIn("Rename tab", self.fake.calls[-1][1])
        self.assertEqual(self.stored(), self.ctx)

    def test_a_key_whose_window_has_closed_since_does_nothing_and_says_so(self) -> None:
        # The process starts a moment after the key. Treating a window that is gone, or one that
        # is not of a remote context, as a window of this machine would act on the wrong store.
        local = ops.new_context("here")
        mine = ops.add_window(local, "w", None)
        storage.save(local)
        self.fake.ls_state[0]["tabs"][0]["windows"].append({"id": 6, "user_vars": {"kitty_context": local.id, "kitty_window": mine.id}})
        for window in (99, 6, "5", None, 5.0, True):
            for request in (("Kill window", "kill_window", window), ("New context window", "new_window", window, "tab"),
                            ("Rename tab", "rename_tab", window, "x"), ("Rename context", "rename_context", window, "x")):
                with self.subTest(window=window, action=request[1]):
                    self.fake.calls.clear()
                    self.assertEqual(self.run_action(*request), 1)
                    self.assertIn("has closed", self.printed)
                    self.assertEqual([c[0] for c in self.fake.calls if c[0] != "ls"], ["action"])  # it only said so
        self.assertEqual(self.stored(), self.ctx)
        self.assertEqual(storage.load(local.id), local)
        self.assertEqual(self.zmx_calls(), [])

    def test_an_error_window_that_cannot_be_shown_does_not_hide_the_failure(self) -> None:
        self.host.disconnect()
        with mock.patch.object(kr, "show_error", side_effect=RuntimeError("no kitty")):
            self.assertEqual(self.run_action("Kill window", "kill_window", 5), 1)
        self.assertIn("not connected", self.printed)

    def test_two_actions_at_once_do_not_lose_each_other_s_change(self) -> None:
        # Each reads the context's file, changes it and writes it back. Without the lock both
        # read before either writes, and the second to write undoes the first. A slow read
        # makes the overlap certain.
        import threading

        real_read, real_write, order = hosts.Ssh.read, hosts.Ssh.write, []

        def slow_read(host, name):
            text = real_read(host, name)
            order.append("read")
            time.sleep(0.4)
            return text

        def noted_write(host, name, text):
            order.append("write")
            real_write(host, name, text)

        # One stand-in for kitty, set up here and not in the threads: patching is not safe to do from two threads.
        with mock.patch.object(hosts.Ssh, "read", slow_read), mock.patch.object(hosts.Ssh, "write", noted_write), \
                mock.patch.object(kr, "_run", side_effect=self.fake):
            threads = [threading.Thread(target=actions.new_window, args=(5, "vsplit")) for _ in range(2)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(30)
        self.assertEqual(order, ["read", "write", "read", "write"])  # one after the other
        self.assertEqual(len(self.stored().tabs[0].windows), 3)  # the first window and both new ones

    def test_windows_that_close_together_are_all_recorded(self) -> None:
        # When kitty quits, every window closes at once and the watcher starts one background
        # process for each. They outlive kitty, and none may undo another's record.
        import threading

        ctx = ops.new_context("quit")
        wins = [ops.add_window(ctx, "w", None) for _ in range(4)]
        storage.save(ctx, self.host)
        failures: list[BaseException] = []

        def record(win_id: str) -> None:
            try:
                actions.mark_closed(ctx.id, win_id, hosts.Ssh("build.example"))
            except BaseException as e:  # noqa: BLE001
                failures.append(e)

        threads = [threading.Thread(target=record, args=(w.id,)) for w in wins]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        self.assertEqual(failures, [])
        stored = storage.load(ctx.id, self.host)
        self.assertEqual([w.state for t in stored.tabs for w in t.windows], [STATE_DETACHED] * 4)

    def test_the_lock_is_a_file_beside_the_connection_s_socket_and_is_released_after_a_failure(self) -> None:
        lock = pathlib.Path(self.host._control_path() + ".lock")
        with self.assertRaises(ZeroDivisionError):
            with self.host.exclusive():
                self.assertTrue(lock.exists())
                1 / 0
        with self.host.exclusive():  # would wait for ever if the failure had kept it
            pass
        self.assertNotEqual(self.host._control_path() + ".lock", hosts.Ssh("other.example")._control_path() + ".lock")
        with hosts.LOCAL.exclusive():  # local store lock is acquired and released cleanly
            self.assertTrue(hosts.LOCAL._lock_path().exists())

    def test_a_captured_zmx_command_goes_over_the_shared_connection_and_cannot_log_in(self) -> None:
        argv = self.host.zmx_argv("kill", "win-11111111")
        dashes = argv.index("--")
        self.assertIn("-n", argv[:dashes])  # it reads nothing
        self.assertNotIn("-t", argv[:dashes])  # captured, not a terminal
        options = [argv[i + 1] for i, word in enumerate(argv[:dashes]) if word == "-o"]
        self.assertEqual(
            sorted(options),
            sorted([self.host._control_path_option(), "ControlMaster=no", "BatchMode=yes", "ProxyCommand=false"]),
        )
        self.assertEqual(len(argv), dashes + 3)
        done = subprocess.run(argv, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=30)
        self.assertEqual((done.returncode, self.zmx_calls()), (0, ["kill win-11111111"]))
        for bad in ("win-1; id", "$(id)", "a b", ""):
            with self.assertRaises(ValueError):
                self.host.zmx_argv("kill", bad)

    def test_a_zmx_that_is_missing_there_does_not_stop_the_window_closing(self) -> None:
        self.use_config({"zmxPath": {"hosts": {"build.example": "/nonexistent/zmx"}}})
        self.assertEqual(self.run_action("Kill window", "kill_window", 5), 0)
        self.assertEqual(self.fake.calls[-1], ["close-window", "--match", "id:5"])
        self.assertEqual(self.stored().tabs, [])


class ControlChannelTests(unittest.TestCase):
    """How a program that is not in kitty's own process reaches kitty."""

    def run_ls(self, listen_on: str | None) -> dict:
        env = {} if listen_on is None else {"KITTY_LISTEN_ON": listen_on}
        with mock.patch.dict(os.environ, env), mock.patch.object(kr.subprocess, "run") as run:
            if listen_on is None:
                os.environ.pop("KITTY_LISTEN_ON", None)
            run.return_value = mock.Mock(returncode=0, stdout="[]", stderr="")
            kr.ls()
        return run.call_args[1]

    def test_a_background_process_passes_its_control_channel_on_to_kitten(self) -> None:
        # kitty hands it an open file and names it fd:<number>; without it `kitten @` cannot reach kitty.
        self.assertEqual(self.run_ls("fd:17")["pass_fds"], (17,))

    def test_a_window_s_program_passes_nothing_on(self) -> None:
        for listen_on in (None, "unix:/tmp/kitty-sock", "fd:", "fd:x"):
            with self.subTest(listen_on=listen_on):
                self.assertEqual(self.run_ls(listen_on)["pass_fds"], ())

    def test_an_error_message_reaches_kitty_as_one_word_with_dollars_doubled(self) -> None:
        with mock.patch.object(kr, "_run") as run:
            kr.show_error("Kill window", "it's \"$HOME\"\nsecond line")
        (args,) = run.call_args[0]
        self.assertEqual(args[0], "action")
        self.assertEqual(len(args), 2)
        self.assertEqual(shlex.split(args[1]), ["show_error", "Kill window", "it's \"$$HOME\"\nsecond line"])

    def test_kitty_would_expand_a_dollar_in_the_title_or_a_tilde_at_the_start_of_either(self) -> None:
        # kitty's parser expands $NAME in every word and a ~ at the start of one (checked against
        # kitty itself outside these tests). A character of no width in front keeps the ~ as it is.
        with mock.patch.object(kr, "_run") as run:
            kr.show_error("$HOME ~ title", "~/x is not ~user")
            kr.show_error("~", "a ~ inside is left alone")
        first, second = (shlex.split(call[0][0][1]) for call in run.call_args_list)
        self.assertEqual(first, ["show_error", "$$HOME ~ title", "\u200b~/x is not ~user"])
        self.assertEqual(second, ["show_error", "\u200b~", "a ~ inside is left alone"])

    def test_in_kitty_is_true_only_inside_the_block(self) -> None:
        self.assertFalse(kr.in_kitty())
        with kr.inside_kitty(FakeBoss(FakeKitty([])), None):
            self.assertTrue(kr.in_kitty())
        self.assertFalse(kr.in_kitty())

    def test_subprocess_oserror_is_wrapped_as_runtime_error(self) -> None:
        # _run() promises RuntimeError on failure on both transports; a missing kitten
        # binary (FileNotFoundError) or invalid KITTY_LISTEN_ON fd (OSError EBADF) must
        # not escape as raw OSError and bypass callers' `except RuntimeError:` handlers.
        import contextlib
        import errno

        for err in (
            FileNotFoundError(errno.ENOENT, "No such file or directory", "/nonexistent/kitten"),
            OSError(errno.EBADF, "Bad file descriptor"),
        ):
            with self.subTest(err=type(err).__name__):
                caught: BaseException | None = None
                with mock.patch.object(kr.subprocess, "run", side_effect=err):
                    try:
                        kr.ls()
                    except BaseException as exc:
                        caught = exc
                self.assertIsInstance(
                    caught,
                    RuntimeError,
                    "L-028: _run() leaked OSError instead of raising RuntimeError",
                )

        # Also exercise the real subprocess.run() path with a nonexistent binary
        # (no mock on subprocess.run), verifying real FileNotFoundError wrapping.
        with self.subTest(err="real_missing_kitten"):
            caught_real: BaseException | None = None
            with mock.patch.dict(os.environ, {}, clear=False), \
                    mock.patch.object(kc, "kitten_bin", return_value="/nonexistent/kitten-bin-l028"):
                os.environ.pop("KITTY_LISTEN_ON", None)
                try:
                    kr.ls()
                except BaseException as exc:
                    caught_real = exc
            self.assertIsInstance(
                caught_real,
                RuntimeError,
                "L-028: _run() leaked OSError instead of raising RuntimeError",
            )

        # context_action.main() must catch the fallback show_error() failure and return 1
        # rather than crashing with an unhandled OSError.
        action_prog = load_kitten("context_action.py")
        action_crashed: BaseException | None = None
        action_code: int | None = None
        with mock.patch.object(
            kr.subprocess,
            "run",
            side_effect=FileNotFoundError(errno.ENOENT, "No such file or directory", "/nonexistent/kitten"),
        ), mock.patch.object(sys, "stderr", new_callable=io.StringIO) as stderr_buf:
            try:
                action_code = action_prog["main"]([json.dumps(["Kill window", "kill_window", 5])])
            except BaseException as exc:
                action_crashed = exc
        self.assertIsNone(
            action_crashed,
            "L-028: _run() leaked OSError instead of raising RuntimeError",
        )
        self.assertEqual(action_code, 1)
        self.assertIn("Kill window", stderr_buf.getvalue())

        # context_selftest.run() must record the reachability check as failed and return None
        # instead of crashing with an unhandled OSError.
        selftest = load_kitten("context_selftest.py")
        selftest["RESULTS"].clear()
        selftest_crashed: BaseException | None = None
        selftest_ret: int | None = -1
        with contextlib.redirect_stdout(io.StringIO()), \
                mock.patch.object(kr, "self_window_id", return_value=5), \
                mock.patch.object(
                    kr.subprocess,
                    "run",
                    side_effect=FileNotFoundError(errno.ENOENT, "No such file or directory", "/nonexistent/kitten"),
                ):
            try:
                selftest_ret = selftest["run"]()
            except BaseException as exc:
                selftest_crashed = exc
        self.assertIsNone(
            selftest_crashed,
            "L-028: _run() leaked OSError instead of raising RuntimeError",
        )
        self.assertIsNone(selftest_ret)
        self.assertIn(("this window can control kitty", False), selftest["RESULTS"])


class RemoteMenuTests(_SshTest):
    """The picker: opening a context on a remote host, and starting a new one there."""

    def setUp(self) -> None:
        super().setUp()
        hosts.add("devbox", "build.example")
        # The picker (window 8) was started from window 5, an ordinary window.
        self.fake = FakeKitty([{"id": 1, "tabs": [{"id": 2, "windows": [{"id": 5, "user_vars": {}}, {"id": 8, "user_vars": {}}]}]}])

    def run_menu(self, command: str, ui: "ScriptedUI") -> bool:
        from contexts import menu

        with mock.patch.object(kr, "_run", side_effect=self.fake):
            return menu.run(command, menu.Caller(anchor=5, self_id=8), ui.as_ui())

    def launches(self) -> list[list[str]]:
        return [c for c in self.fake.calls if c[0] == "launch"]

    def test_picking_a_context_on_a_host_opens_it_and_closes_the_picker(self) -> None:
        ctx = self.remote_context("api")
        ui = ScriptedUI(picks=[(None, 1), (None, 1)])  # the host, then the context (row 0 is New context)
        self.assertTrue(self.run_menu("hosts", ui))
        from contexts import menu

        self.assertEqual(ui.items[1], ["New context on devbox", menu.ctx_label(ctx)])
        (launch,) = self.launches()
        self.assertIn("kitty_host=build.example", launch)
        self.assertIn(f"kitty_context={ctx.id}", launch)
        self.assertEqual(self.fake.calls[-1], ["close-window", "--match", "id:8"])
        self.assertEqual(ui.said[-1], "opened: api")
        self.assertEqual(self.logged("LOGIN"), 1)
        self.assertEqual(os.listdir(self._tmp.name), ["hosts.json"])  # nothing about it is kept here

    def test_a_new_context_on_a_host_is_created_there_and_opened(self) -> None:
        ui = ScriptedUI(picks=[(None, 1), (None, 0)], asks=["api"])
        self.assertTrue(self.run_menu("hosts", ui))
        (there,) = storage.list_all(self.host)
        self.assertEqual(there.label, "api")
        (launch,) = self.launches()
        self.assertIn(f"kitty_context={there.id}", launch)
        self.assertIn("kitty_host=build.example", launch)
        self.assertEqual(os.listdir(self._tmp.name), ["hosts.json"])

    def test_a_host_with_no_contexts_offers_a_new_one(self) -> None:
        ui = ScriptedUI(picks=[(None, 1), None])
        self.assertTrue(self.run_menu("hosts", ui))
        self.assertEqual(ui.items[1], ["New context on devbox"])
        self.assertEqual((ui.prompts[1], ui.headers[1]), ("devbox> ", None))

    def test_when_zmx_cannot_run_there_nothing_is_created_or_opened(self) -> None:
        existing = self.remote_context("api")
        before = (self.remote_store / f"{existing.id}.json").read_bytes()
        config = self.use_config({"zmxPath": {"hosts": {"build.example": "/nonexistent/zmx"}}})
        for picks in ([(None, 1), (None, 0)], [(None, 1), (None, 1)]):  # a new context; the existing one
            with self.subTest(picks=picks):
                ui = ScriptedUI(picks=list(picks), asks=["never asked"])
                self.assertFalse(self.run_menu("hosts", ui))
                self.assertIn("/nonexistent/zmx is not a program there", ui.said[-1])
                self.assertIn(str(config), ui.said[-1])
                self.assertEqual(ui.asks, ["never asked"])  # it failed before asking for a name
                self.assertEqual(self.launches(), [])
                self.assertEqual(os.listdir(self.remote_store), [f"{existing.id}.json"])
                self.assertEqual((self.remote_store / f"{existing.id}.json").read_bytes(), before)

    def test_new_context_asks_where_once_a_host_is_saved(self) -> None:
        ui = ScriptedUI(picks=[(None, 1)], asks=["there"])
        self.assertTrue(self.run_menu("new_context", ui))
        self.assertEqual(ui.items, [["This machine", "devbox  (build.example)"]])
        self.assertEqual(ui.prompts, ["where> "])
        self.assertEqual([w.label for w in storage.list_all(self.host)], ["there"])
        self.assertEqual(storage.list_all(), [])
        self.assertIn("kitty_host=build.example", self.launches()[0])

    def test_this_machine_is_the_first_choice_and_contacts_no_host(self) -> None:
        ui = ScriptedUI(picks=[(None, 0)], asks=["here"])
        self.assertTrue(self.run_menu("new_context", ui))
        self.assertEqual([w.label for w in storage.list_all()], ["here"])
        self.assertEqual(self.log.read_text(), "")
        self.assertFalse([word for word in self.launches()[0] if word.startswith("kitty_host=")])

    def test_the_context_list_has_this_machine_first_and_then_each_host(self) -> None:
        from contexts import menu

        here, there = ops.new_context("zeta"), self.remote_context("api")
        storage.save(here)
        hosts.add("Another", "other.example")  # not connected
        self.host.connect()
        ui = ScriptedUI(picks=[None])
        self.assertTrue(self.run_menu("select", ui))
        self.assertEqual(ui.items, [[
            "New context",
            "Add remote host",
            f"local    {menu.ctx_label(here)}",
            "Another  [not connected: Enter logs in]",
            f"devbox   {menu.ctx_label(there)}",
        ]])
        self.assertEqual(self.logged("LOGIN"), 1)  # the one above

    def test_a_context_on_a_host_opens_from_the_context_list(self) -> None:
        storage.save(ops.new_context("here"))
        first, second = self.remote_context("alpha"), self.remote_context("beta")
        self.host.connect()
        for row, ctx in ((3, first), (4, second)):
            with self.subTest(row=row):
                self.fake.calls.clear()
                self.assertTrue(self.run_menu("select", ScriptedUI(picks=[(None, row)])))
                (launch,) = self.launches()
                self.assertIn(f"kitty_context={ctx.id}", launch)
                self.assertIn("kitty_host=build.example", launch)

    def test_a_context_on_a_host_without_zmx_is_not_opened_from_the_context_list(self) -> None:
        self.remote_context("api")
        self.host.connect()
        self.use_config({"zmxPath": {"hosts": {"build.example": "/nonexistent/zmx"}}})
        ui = ScriptedUI(picks=[(None, 2)])
        self.assertFalse(self.run_menu("select", ui))
        self.assertIn("/nonexistent/zmx is not a program there", ui.said[-1])
        self.assertEqual(self.launches(), [])

    def test_a_host_that_is_not_connected_logs_in_from_its_row(self) -> None:
        ctx = self.remote_context("api")
        ui = ScriptedUI(picks=[(None, 2), (None, 1)])  # its row, then the context in its own list
        self.assertTrue(self.run_menu("select", ui))
        self.assertEqual((ui.prompts, self.logged("LOGIN")), (["context> ", "devbox> "], 1))
        self.assertIn(f"kitty_context={ctx.id}", self.launches()[0])

    def test_a_connected_host_with_nothing_to_open_still_has_a_row(self) -> None:
        self.host.connect()
        ui = ScriptedUI(picks=[(None, 2), None])
        self.assertTrue(self.run_menu("select", ui))
        self.assertEqual(ui.items[0][2:], ["devbox  [no contexts: Enter starts one]"])
        self.assertEqual(ui.items[1], ["New context on devbox"])

    def test_damaged_files_on_a_host_are_counted_in_the_context_list_and_named_in_its_own(self) -> None:
        self.remote_context("api")
        (self.remote_store / "ctx-0000000d.json").write_text("{ truncated")
        self.host.connect()
        ui = ScriptedUI(picks=[(None, 3), None])
        self.assertTrue(self.run_menu("select", ui))
        self.assertEqual(ui.items[0][3], "devbox  [1 damaged file(s) skipped: Enter names them]")
        self.assertIn("skipped ctx-0000000d.json", ui.headers[1])

    def test_a_silent_host_does_not_hide_the_others(self) -> None:
        self.host.connect()
        silent = pathlib.Path(self._base.name) / "silent"
        silent.touch()
        ui = ScriptedUI(picks=[None])
        with mock.patch.dict(os.environ, {"FAKE_SSH_SILENT": str(silent)}), mock.patch.object(hosts, "ANSWER_TIMEOUT", 0.3):
            self.assertTrue(self.run_menu("select", ui))
        self.assertEqual(ui.items[0][2:], ["devbox  [no answer: Enter tries again]"])

    def test_add_remote_host_is_in_the_context_list(self) -> None:
        hosts.remove("devbox")
        ui = ScriptedUI(picks=[(None, 1), None], asks=["lab", "lab.example"])
        self.assertTrue(self.run_menu("select", ui))
        self.assertEqual((ui.items[0], hosts.saved()), (["New context", "Add remote host"], {"lab": "lab.example"}))

    def test_a_damaged_list_of_hosts_is_named_above_the_context_list(self) -> None:
        ctx = ops.new_context("here")
        storage.save(ctx)
        hosts.LOCAL.write(hosts.HOSTS_FILE, "{ truncated")
        ui = ScriptedUI(picks=[(None, 2)])
        self.assertTrue(self.run_menu("select", ui))
        self.assertIn("skipped the remote hosts: hosts.json", ui.headers[0])
        self.assertEqual(ui.said, ["opened: here"])

    def test_new_context_from_the_context_list_asks_where_too(self) -> None:
        ui = ScriptedUI(picks=[(None, 0), (None, 1)], asks=["there"])  # New context, then the host
        self.assertTrue(self.run_menu("select", ui))
        self.assertEqual([w.label for w in storage.list_all(self.host)], ["there"])

    def test_with_two_hosts_saved_the_one_picked_is_the_one_used(self) -> None:
        hosts.add("another", "other.example")  # listed before devbox
        for row, address in ((1, "other.example"), (2, "build.example")):
            with self.subTest(row=row):
                self.fake.calls.clear()
                ui = ScriptedUI(picks=[(None, row)], asks=[f"on-{row}"])
                self.assertTrue(self.run_menu("new_context", ui))
                self.assertEqual(ui.items[0], ["This machine", "another  (other.example)", "devbox  (build.example)"])
                self.assertIn(f"kitty_host={address}", self.launches()[0])

    def test_with_two_contexts_on_a_host_the_one_picked_is_the_one_opened(self) -> None:
        first, second = self.remote_context("alpha"), self.remote_context("beta")
        for row, ctx in ((1, first), (2, second)):
            with self.subTest(row=row):
                self.fake.calls.clear()
                ui = ScriptedUI(picks=[(None, 1), (None, row)])  # the host, then the context
                self.assertTrue(self.run_menu("hosts", ui))
                self.assertIn(f"kitty_context={ctx.id}", self.launches()[0])

    def test_cancelling_where_creates_nothing(self) -> None:
        self.assertTrue(self.run_menu("new_context", ScriptedUI(picks=[None])))
        self.assertEqual((storage.list_all(), self.log.read_text(), self.launches()), ([], "", []))

    def test_with_no_host_saved_nothing_is_asked_about_where(self) -> None:
        hosts.remove("devbox")
        ui = ScriptedUI(picks=[], asks=["here"])  # a where> question would have no scripted answer
        self.assertTrue(self.run_menu("new_context", ui))
        self.assertEqual([w.label for w in storage.list_all()], ["here"])

    def test_a_damaged_list_of_hosts_does_not_stop_a_context_on_this_machine(self) -> None:
        hosts.LOCAL.write(hosts.HOSTS_FILE, "{ truncated")
        ui = ScriptedUI(picks=[], asks=["here"])
        self.assertTrue(self.run_menu("new_context", ui))
        self.assertIn("Remote hosts are not offered: hosts.json", ui.said[0])
        self.assertEqual([w.label for w in storage.list_all()], ["here"])

    def test_a_cancelled_name_creates_nothing_on_the_host(self) -> None:
        ui = ScriptedUI(picks=[(None, 1)], asks=[None])
        self.assertTrue(self.run_menu("new_context", ui))
        self.assertEqual((os.listdir(self.remote_store), self.launches()), ([], []))


class SshDeleteTests(_SshTest):
    """Removing a store file on another machine, through the stand-in ssh and a real shell."""

    def test_it_says_whether_the_file_was_there_under_every_login_shell(self) -> None:
        self.host.connect()
        for shell in ("sh", "bash", "zsh", "fish", "dash"):
            with self.subTest(shell=shell):
                if not shutil.which(shell):
                    self.skipTest(f"{shell} is not installed")
                with mock.patch.dict(os.environ, {"FAKE_SSH_SHELL": shutil.which(shell)}):
                    self.host.write("ctx-00000001.json", "{}\n")
                    self.host.write("ctx-00000002.json", "{}\n")
                    self.assertIs(self.host.delete("ctx-00000001.json"), True)
                    self.assertEqual(os.listdir(self.remote_store), ["ctx-00000002.json"])  # only the one named
                    self.assertIs(self.host.delete("ctx-00000001.json"), False)
                    self.assertEqual(os.listdir(self.remote_store), ["ctx-00000002.json"])

    def test_the_store_is_the_one_in_the_home_directory_there_when_none_is_named(self) -> None:
        self.host.connect()
        with mock.patch.dict(os.environ, {"FAKE_SSH_REMOTE_STORE": ""}):
            self.assertIs(self.host.delete("ctx-00000001.json"), False)  # no store directory yet
            self.host.write("ctx-00000001.json", "{}\n")
            store = pathlib.Path(os.environ["FAKE_SSH_REMOTE_HOME"]) / ".local" / "share" / "kitty-contexts"
            self.assertEqual(os.listdir(store), ["ctx-00000001.json"])
            self.assertIs(self.host.delete("ctx-00000001.json"), True)
            self.assertEqual(os.listdir(store), [])

    def test_what_the_login_shell_prints_first_is_not_taken_for_the_answer(self) -> None:
        self.host.connect()
        with mock.patch.dict(os.environ, {"FAKE_SSH_BANNER": "file-removed\n"}):
            self.assertIs(self.host.delete("ctx-00000001.json"), False)
        self.host.write("ctx-00000001.json", "{}\n")
        with mock.patch.dict(os.environ, {"FAKE_SSH_BANNER": "file-absent\n"}):
            self.assertIs(self.host.delete("ctx-00000001.json"), True)
        self.assertEqual(os.listdir(self.remote_store), [])

    def test_a_name_a_shell_could_misread_is_refused_and_nothing_runs(self) -> None:
        self.host.connect()
        before = self.log.read_text()
        for name in ("a b", "x; id", "$(id)", "../x", "a'b", "*", ""):
            with self.assertRaises(ValueError):
                self.host.delete(name)
        self.assertEqual(self.log.read_text(), before)

    def test_without_a_connection_it_fails_at_once_and_never_logs_in(self) -> None:
        (self.remote_store / "ctx-00000001.json").write_text("{}\n")
        with self.assertRaises(hosts.HostError) as raised:
            self.host.delete("ctx-00000001.json")
        self.assertEqual(str(raised.exception), "build.example: not connected")
        self.assertEqual(self.log.read_text(), "")
        self.assertEqual(os.listdir(self.remote_store), ["ctx-00000001.json"])

    def test_a_reply_that_is_no_answer_is_an_error_not_a_missing_file(self) -> None:
        self.host.connect()
        self.host.write("ctx-00000001.json", "{}\n")
        with mock.patch.dict(os.environ, {"FAKE_SSH_SHELL": shutil.which("true")}):  # runs nothing, prints nothing
            with self.assertRaises(hosts.HostError) as raised:
                self.host.delete("ctx-00000001.json")
        self.assertEqual(str(raised.exception), "build.example: the reply was not in the expected form")

    @unittest.skipIf(os.geteuid() == 0, "root can remove a file from a read-only directory")
    def test_a_file_that_cannot_be_removed_is_an_error_and_stays(self) -> None:
        self.host.connect()
        self.host.write("ctx-00000001.json", "{}\n")
        self.remote_store.chmod(0o555)
        try:
            with self.assertRaises(hosts.HostError) as raised:
                self.host.delete("ctx-00000001.json")
        finally:
            self.remote_store.chmod(0o755)
        self.assertIn("build.example: ", str(raised.exception))
        self.assertEqual(os.listdir(self.remote_store), ["ctx-00000001.json"])

    def test_the_store_deletes_a_context_there(self) -> None:
        ctx = self.remote_context("api")
        self.host.connect()
        self.assertTrue(storage.delete(ctx.id, self.host))
        self.assertEqual(os.listdir(self.remote_store), [])
        self.assertFalse(storage.delete(ctx.id, self.host))


class OpenWindowsOfAMachineTests(unittest.TestCase):
    """kitty_cmd.open_window_map: which of a context's stored windows are open in kitty."""

    STATE = [{"id": 1, "tabs": [{"id": 2, "windows": [
        {"id": 5, "user_vars": {"kitty_context": "ctx-0000000a", "kitty_window": "win-00000001"}},
        {"id": 6, "user_vars": {"kitty_context": "ctx-0000000a", "kitty_window": "win-00000002", "kitty_host": "build.example"}},
        {"id": 7, "user_vars": {"kitty_context": "ctx-0000000a", "kitty_window": "win-00000003", "kitty_host": "other.example"}},
        {"id": 8, "user_vars": {"kitty_context": "ctx-0000000b", "kitty_window": "win-00000004", "kitty_host": "build.example"}},
        {"id": 9, "user_vars": {"kitty_context": "ctx-0000000a", "kitty_window": "win-00000005", "kitty_host": ""}},
        {"id": 10, "user_vars": {}},
    ]}]}]

    def test_only_the_windows_of_the_machine_asked_about_count(self) -> None:
        # A context on another machine can carry the same id as one here.
        self.assertEqual(kc.open_window_map(self.STATE, "ctx-0000000a"), {"win-00000001": 5, "win-00000005": 9})
        self.assertEqual(kc.open_window_map(self.STATE, "ctx-0000000a", None), {"win-00000001": 5, "win-00000005": 9})
        self.assertEqual(kc.open_window_map(self.STATE, "ctx-0000000a", "build.example"), {"win-00000002": 6})
        self.assertEqual(kc.open_window_map(self.STATE, "ctx-0000000a", "other.example"), {"win-00000003": 7})
        self.assertEqual(kc.open_window_map(self.STATE, "ctx-0000000b", "build.example"), {"win-00000004": 8})
        self.assertEqual(kc.open_window_map(self.STATE, "ctx-0000000b"), {})
        self.assertEqual(kc.open_window_map(self.STATE, "ctx-0000000a", "nowhere.example"), {})


class RemotePickerCommandTests(_SshTest):
    """The picker's Rename context, Kill context and Detached windows, for a context on a remote host."""

    def setUp(self) -> None:
        super().setUp()
        hosts.add("devbox", "build.example")
        self.remote_program("opt/bin/zmx", f'echo "$*" >> "{self._base.name}/zmx_calls"')
        here = pathlib.Path(self._base.name) / "zmx-here"  # this machine's zmx: only looked up, never run
        here.write_text("#!/bin/sh\nexit 0\n")
        here.chmod(0o755)
        self.use_config({"zmxPath": {"default": str(here), "hosts": {"build.example": "~/opt/bin/zmx"}}})
        self.kitty()

    def kitty(self, *windows: dict) -> None:
        """The stand-in kitty: the picker (window 8) was started from window 5, an ordinary window."""
        base = [{"id": 5, "user_vars": {}}, {"id": 8, "user_vars": {}}]
        self.fake = FakeKitty([{"id": 1, "tabs": [{"id": 2, "windows": base + list(windows)}]}])

    def window(self, kitty_id: int, ctx: Context, win: Window, host: str | None = "build.example") -> dict:
        linked = {"kitty_context": ctx.id, "kitty_window": win.id}
        if host:
            linked["kitty_host"] = host
        return {"id": kitty_id, "user_vars": linked}

    def put(self, ctx: Context) -> Context:
        """Store `ctx` on the 'remote' machine as the store writes it, without a connection."""
        memory = MemoryHost()
        storage.save(ctx, memory)
        for name, text in memory.files.items():
            (self.remote_store / name).write_text(text)
        return ctx

    def api(self) -> tuple[Context, Window, Window, Window]:
        """A context on the host. `a` and `b` share a tab, `c` has its own; b and c are detached."""
        ctx = ops.new_context("api")
        a = ops.add_window(ctx, "editor", "/tmp")
        b = ops.add_window(ctx, "logs", "/tmp", tab_id=ctx.tabs[0].id, placement="hsplit")
        c = ops.add_window(ctx, "shell", None)
        ops.set_state(ctx, b.id, STATE_DETACHED)
        ops.set_state(ctx, c.id, STATE_DETACHED)
        return self.put(ctx), a, b, c

    def run_menu(self, command: str, ui: "ScriptedUI") -> bool:
        from contexts import menu

        with mock.patch.object(kr, "_run", side_effect=self.fake):
            return menu.run(command, menu.Caller(anchor=5, self_id=8), ui.as_ui())

    def there(self, ctx: Context) -> Context | None:
        """The context as the remote store holds it now, read without the connection."""
        path = self.remote_store / f"{ctx.id}.json"
        return storage._parse(path.name, path.read_text()) if path.exists() else None

    def zmx_calls(self) -> list[str]:
        calls = pathlib.Path(self._base.name) / "zmx_calls"
        return calls.read_text().splitlines() if calls.exists() else []

    def closed(self) -> list[str]:
        return [c[2] for c in self.fake.calls if c[0] == "close-window"]

    def launches(self) -> list[list[str]]:
        return [c for c in self.fake.calls if c[0] == "launch"]

    HOST, FIRST = (None, 1), (None, 0)  # the host's row in the where> list; the first row of the next list

    # ---- kill

    def test_killing_a_context_on_a_host_deletes_it_there_ends_its_sessions_and_closes_its_windows(self) -> None:
        ctx, a, b, c = self.api()
        storage.save(ctx)  # a context here that happens to carry the same ids, and is open
        storage.add_open_id(ctx.id)
        twin = (pathlib.Path(self._tmp.name) / f"{ctx.id}.json").read_bytes()
        self.kitty(self.window(6, ctx, a), self.window(7, ctx, a, host=None), self.window(9, ctx, a, host="other.example"))
        ui = ScriptedUI(picks=[self.HOST, self.FIRST], confirms=[True])
        self.assertTrue(self.run_menu("kill_context", ui))
        self.assertEqual(ui.prompts, ["where> ", "kill> "])
        self.assertEqual(ui.asked, ["Kill 'api' on build.example and end its 3 zmx session(s)?"])
        self.assertEqual(os.listdir(self.remote_store), [])
        self.assertEqual(self.zmx_calls(), [f"kill {a.id} {b.id} {c.id}"])
        self.assertEqual(self.closed(), ["id:6"])  # not the window of the context here, nor of a third machine
        self.assertEqual((pathlib.Path(self._tmp.name) / f"{ctx.id}.json").read_bytes(), twin)
        self.assertEqual(storage.load_open_ids(), [ctx.id])  # this machine's list for startup restore is not touched
        self.assertEqual(self.logged("LOGIN"), 1)

    def test_a_kill_that_is_not_confirmed_changes_nothing_there(self) -> None:
        ctx, a, b, c = self.api()
        self.kitty(self.window(6, ctx, a))
        self.assertTrue(self.run_menu("kill_context", ScriptedUI(picks=[self.HOST, self.FIRST], confirms=[False])))
        self.assertEqual((self.there(ctx), self.zmx_calls(), self.closed()), (ctx, [], []))

    def test_killing_on_this_machine_asks_no_host_and_leaves_a_host_s_context_with_the_same_id(self) -> None:
        ctx, a, b, c = self.api()
        storage.save(ctx)
        storage.add_open_id(ctx.id)
        self.kitty(self.window(6, ctx, a, host=None), self.window(7, ctx, a))
        ui = ScriptedUI(picks=[(None, 0), self.FIRST], confirms=[True])
        with mock.patch.object(actions.subprocess, "run") as zmx:
            self.assertTrue(self.run_menu("kill_context", ui))
        self.assertEqual(ui.asked, ["Kill 'api' and end its 3 zmx session(s)?"])
        self.assertEqual([call[0][0] for call in zmx.call_args_list], [hosts.LOCAL.zmx_argv("kill", a.id, b.id, c.id)])
        self.assertEqual(self.closed(), ["id:6"])
        self.assertEqual((storage.load(ctx.id), storage.load_open_ids()), (None, []))
        self.assertEqual(self.there(ctx), ctx)
        self.assertEqual(self.log.read_text(), "")  # no host was logged in to or asked anything

    def test_with_two_contexts_on_a_host_the_one_picked_is_the_one_killed(self) -> None:
        first, second = self.put(ops.new_context("alpha")), self.put(ops.new_context("beta"))
        self.assertTrue(self.run_menu("kill_context", ScriptedUI(picks=[self.HOST, (None, 1)], confirms=[True])))
        self.assertEqual(os.listdir(self.remote_store), [f"{first.id}.json"])

    # ---- rename

    def test_renaming_a_context_on_a_host_is_recorded_there(self) -> None:
        first, second = self.put(ops.new_context("alpha")), self.put(ops.new_context("beta"))
        storage.save(second)  # the one here with the same id keeps its name
        ui = ScriptedUI(picks=[self.HOST, (None, 1)], asks=["billing"])
        self.assertTrue(self.run_menu("rename_context", ui))
        self.assertEqual(ui.prompts, ["where> ", "rename> "])
        self.assertEqual(ui.asked, ["New name for 'beta' on build.example: "])
        self.assertEqual((self.there(first).label, self.there(second).label, storage.load(second.id).label), ("alpha", "billing", "beta"))
        self.assertEqual(ui.said[-1], "renamed to billing")
        self.assertEqual(self.fake.calls, [])  # nothing is asked of kitty

    def test_renaming_on_this_machine_asks_no_host(self) -> None:
        here = ops.new_context("here")
        storage.save(here)
        ui = ScriptedUI(picks=[(None, 0), self.FIRST], asks=["there"])
        self.assertTrue(self.run_menu("rename_context", ui))
        self.assertEqual(ui.asked, ["New name for 'here': "])
        self.assertEqual((storage.load(here.id).label, self.log.read_text()), ("there", ""))

    # ---- which machine

    def test_cancelling_where_does_nothing_and_contacts_no_host(self) -> None:
        ctx, a, b, c = self.api()
        for command in ("rename_context", "kill_context", "detached"):
            with self.subTest(command=command):
                ui = ScriptedUI(picks=[None])
                self.assertTrue(self.run_menu(command, ui))
                self.assertEqual(ui.items, [["This machine", "devbox  (build.example)"]])
                self.assertEqual((ui.said, self.fake.calls, self.log.read_text(), self.there(ctx)), ([], [], "", ctx))

    def test_with_no_host_saved_nothing_is_asked_about_where(self) -> None:
        hosts.remove("devbox")
        here = ops.new_context("here")
        ops.add_window(here, "w", None)
        storage.save(here)
        for command, ui, prompt in (
            ("rename_context", ScriptedUI(picks=[self.FIRST], asks=[""]), "rename> "),
            ("kill_context", ScriptedUI(picks=[self.FIRST], confirms=[False]), "kill> "),
            ("detached", ScriptedUI(picks=[None]), "detached> "),
        ):
            with self.subTest(command=command):
                self.assertTrue(self.run_menu(command, ui))
                self.assertEqual(ui.prompts, [prompt])  # a where> question would have come first
        self.assertEqual(self.log.read_text(), "")

    def test_a_host_with_nothing_to_show_says_so_and_names_it(self) -> None:
        for command, said in (
            ("rename_context", "No contexts on build.example yet."),
            ("kill_context", "No contexts on build.example yet."),
            ("detached", "No detached windows on build.example."),
        ):
            with self.subTest(command=command):
                ui = ScriptedUI(picks=[self.HOST])
                self.assertTrue(self.run_menu(command, ui))
                self.assertEqual(ui.said[-1], said)
        self.assertEqual(self.logged("LOGIN"), 1)  # the connection is shared by the commands that follow

    def test_when_zmx_cannot_run_there_it_fails_before_anything_is_listed_or_changed(self) -> None:
        ctx, a, b, c = self.api()
        config = self.use_config({"zmxPath": {"hosts": {"build.example": "/nonexistent/zmx"}}})
        for command in ("rename_context", "kill_context", "detached"):
            with self.subTest(command=command):
                ui = ScriptedUI(picks=[self.HOST])
                self.assertFalse(self.run_menu(command, ui))  # False keeps the picker's tab open
                self.assertIn("/nonexistent/zmx is not a program there", ui.said[-1])
                self.assertIn(str(config), ui.said[-1])
                self.assertEqual((ui.prompts, self.there(ctx)), (["where> "], ctx))

    def test_a_login_that_fails_is_reported_and_nothing_is_listed(self) -> None:
        ctx, a, b, c = self.api()
        with mock.patch.dict(os.environ, {"FAKE_SSH_REFUSE": "1"}):
            for command in ("rename_context", "kill_context", "detached"):
                with self.subTest(command=command):
                    ui = ScriptedUI(picks=[self.HOST])
                    self.assertFalse(self.run_menu(command, ui))
                    self.assertEqual(ui.said[-1], "Failed: could not connect to build.example")
                    self.assertEqual(ui.prompts, ["where> "])

    def test_with_two_hosts_saved_the_one_picked_is_the_one_used(self) -> None:
        hosts.add("another", "other.example")  # listed before devbox
        ui = ScriptedUI(picks=[(None, 2)])
        self.assertTrue(self.run_menu("kill_context", ui))
        self.assertEqual(ui.items[0], ["This machine", "another  (other.example)", "devbox  (build.example)"])
        self.assertEqual(ui.said[-1], "No contexts on build.example yet.")

    # ---- detached windows

    def test_the_detached_list_of_a_host_shows_its_stored_windows_that_are_not_open_here(self) -> None:
        ctx, a, b, c = self.api()
        closed = ops.new_context("zeta")
        z = ops.add_window(closed, "w", None)
        self.put(closed)
        here = ops.new_context("here")  # a context of this machine is not in a host's list
        ops.set_state(here, ops.add_window(here, "w", None).id, STATE_DETACHED)
        storage.save(here)
        # `a` is open here. A window of this machine with zeta's ids does not make zeta open.
        self.kitty(self.window(6, ctx, a), self.window(7, closed, z, host=None))
        ui = ScriptedUI(picks=[self.HOST, None])
        self.assertTrue(self.run_menu("detached", ui))
        self.assertEqual(ui.prompts, ["where> ", "detached> "])
        self.assertEqual(ui.items[1], [f"api / editor / {b.id}", f"api / shell / {c.id}", f"zeta / w / {z.id}  [context closed]"])

    def test_the_detached_list_of_a_host_names_a_file_there_that_cannot_be_read(self) -> None:
        ctx, a, b, c = self.api()
        (self.remote_store / "ctx-0000000d.json").write_text("{ truncated")
        ui = ScriptedUI(picks=[self.HOST, None])
        self.assertTrue(self.run_menu("detached", ui))
        self.assertTrue(ui.headers[1].startswith("skipped ctx-0000000d.json: "), ui.headers)
        self.assertEqual(len(ui.items[1]), 3)

    def test_enter_on_a_closed_context_of_this_machine_says_to_select_it(self) -> None:
        here = ops.new_context("here")
        ops.set_state(here, ops.add_window(here, "w", None).id, STATE_DETACHED)
        storage.save(here)
        ui = ScriptedUI(picks=[(None, 0), self.FIRST])
        self.assertTrue(self.run_menu("detached", ui))
        self.assertEqual(ui.said[-1], "'here' isn't open. Select it first, then reattach.")

    def test_the_detached_list_of_this_machine_ignores_the_windows_of_a_host(self) -> None:
        ctx, a, b, c = self.api()
        storage.save(ctx)
        self.kitty(self.window(6, ctx, a), self.window(7, ctx, b), self.window(9, ctx, c))  # all three are open, on the host
        ui = ScriptedUI(picks=[(None, 0), None])
        self.assertTrue(self.run_menu("detached", ui))
        self.assertEqual(ui.items[1], [f"api / editor / {w.id}  [context closed]" for w in (a, b)] + [f"api / shell / {c.id}  [context closed]"])
        self.assertEqual(self.log.read_text(), "")

    def test_enter_reattaches_a_window_of_a_host_beside_its_open_sibling(self) -> None:
        ctx, a, b, c = self.api()
        self.kitty(self.window(6, ctx, a), self.window(7, ctx, a, host=None))
        ui = ScriptedUI(picks=[self.HOST, self.FIRST])
        self.assertTrue(self.run_menu("detached", ui))
        (launch,) = self.launches()
        self.assertEqual(launch[1], "--type=window")
        self.assertEqual(launch[launch.index("--match") + 1], "window_id:6")  # not the window of this machine
        self.assertEqual(launch[launch.index("--location") + 1], "hsplit")
        variables = [launch[i + 1] for i, word in enumerate(launch) if word == "--var"]
        self.assertEqual(sorted(variables), sorted([f"kitty_context={ctx.id}", f"kitty_window={b.id}", "kitty_host=build.example"]))
        self.assertNotIn("--cwd", launch)
        command, _ = self.host.attach_command(b.id, "/tmp")
        self.assertEqual(launch[-len(command):], command)
        states = {w.id: w.state for t in self.there(ctx).tabs for w in t.windows}
        self.assertEqual(states, {a.id: STATE_OPEN, b.id: STATE_OPEN, c.id: STATE_DETACHED})
        self.assertEqual(ui.said[-1], "reattached into api")
        self.assertEqual(os.listdir(self._tmp.name), ["hosts.json"])  # nothing about it is kept here

    def test_a_window_whose_tab_is_not_open_is_reattached_as_a_tab(self) -> None:
        ctx, a, b, c = self.api()
        self.kitty(self.window(6, ctx, a))
        self.assertTrue(self.run_menu("detached", ScriptedUI(picks=[self.HOST, (None, 1)])))
        (launch,) = self.launches()
        self.assertEqual((launch[1], launch[launch.index("--match") + 1], launch[launch.index("--tab-title") + 1]), ("--type=tab", "window_id:6", "shell"))
        self.assertIn(f"kitty_window={c.id}", launch)
        self.assertIn("kitty_host=build.example", launch)

    def test_enter_on_a_context_that_is_not_open_says_where_to_open_it(self) -> None:
        ctx, a, b, c = self.api()
        self.kitty(self.window(7, ctx, a, host=None))  # open on this machine only: the host's one is not
        ui = ScriptedUI(picks=[self.HOST, self.FIRST])
        self.assertTrue(self.run_menu("detached", ui))
        self.assertEqual(ui.said[-1], "'api' isn't open. Open it from Remote hosts first, then reattach.")
        self.assertEqual((self.launches(), self.there(ctx)), ([], ctx))

    def test_ctrl_x_prunes_a_window_of_a_host_after_asking(self) -> None:
        ctx, a, b, c = self.api()
        self.kitty(self.window(6, ctx, a))
        for confirmed in (False, True):
            with self.subTest(confirmed=confirmed):
                ui = ScriptedUI(picks=[self.HOST, ("ctrl-x", 1)], confirms=[confirmed])
                self.assertTrue(self.run_menu("detached", ui))
                self.assertEqual(ui.asked, [f"End the zmx session for {c.id} on build.example?"])
                left = [w.id for t in self.there(ctx).tabs for w in t.windows]
                self.assertEqual((left, self.zmx_calls()), ([a.id, b.id], [f"kill {c.id}"]) if confirmed else ([a.id, b.id, c.id], []))
        self.assertEqual(ui.said[-1], "pruned")
        self.assertEqual(self.closed(), [])

    def test_f3_prunes_every_detached_window_of_a_host_after_asking(self) -> None:
        ctx, a, b, c = self.api()
        storage.save(ctx)
        twin = (pathlib.Path(self._tmp.name) / f"{ctx.id}.json").read_bytes()
        self.kitty(self.window(6, ctx, a))
        ui = ScriptedUI(picks=[self.HOST, ("f3", 0)], confirms=[True])
        self.assertTrue(self.run_menu("detached", ui))
        self.assertEqual(ui.asked, ["End the zmx sessions of all 2 detached window(s) on build.example?"])
        self.assertEqual([w.id for t in self.there(ctx).tabs for w in t.windows], [a.id])
        self.assertEqual(self.zmx_calls(), [f"kill {b.id}", f"kill {c.id}"])
        self.assertEqual(ui.said[-1], "pruned 2 of 2")
        self.assertEqual((pathlib.Path(self._tmp.name) / f"{ctx.id}.json").read_bytes(), twin)

    def test_the_detached_list_asks_the_host_once_for_its_contexts(self) -> None:
        self.api()
        self.assertTrue(self.run_menu("detached", ScriptedUI(picks=[self.HOST, None])))
        # The login, the zmx check, and one read of every context file. A question to another machine is slow.
        self.assertEqual(self.logged("RUN"), 3)

    def test_when_some_windows_cannot_be_pruned_the_picker_says_which_and_stays_open(self) -> None:
        ctx, a, b, c = self.api()
        storage.save(ctx)  # the same windows are detached on this machine too
        real = actions.prune_window

        def prune(ctx_id, win_id, host):
            if win_id == b.id:
                raise hosts.HostError("build.example: not connected")
            real(ctx_id, win_id, host)

        self.kitty(self.window(6, ctx, a), self.window(7, ctx, a, host=None))  # `a` is open, of both machines
        for row, on in ((0, ""), (1, " on build.example")):  # this machine, then the host
            with self.subTest(row=row):
                ui = ScriptedUI(picks=[(None, row), ("f3", 0)], confirms=[True])
                with mock.patch.object(actions, "prune_window", prune), mock.patch.object(actions, "_kill_zmx") as kill:
                    self.assertFalse(self.run_menu("detached", ui))  # False keeps the picker's tab open
                self.assertEqual(ui.asked, [f"End the zmx sessions of all 2 detached window(s){on}?"])
                self.assertEqual(
                    ui.said[-3:],
                    ["pruned 1 of 2", f"  failed {b.id}: build.example: not connected", "Failed: 1 of 2 could not be pruned"],
                )
                # The window after the one that failed was still pruned, on the machine asked about.
                ((win_id, machine),) = [call[0] for call in kill.call_args_list]
                self.assertEqual((win_id, machine.address), (c.id, "build.example" if row else None))
        self.assertEqual([w.id for t in storage.load(ctx.id).tabs for w in t.windows], [a.id, b.id])
        self.assertEqual([w.id for t in self.there(ctx).tabs for w in t.windows], [a.id, b.id])

    def test_pruning_refuses_a_window_that_is_open_on_that_machine_only(self) -> None:
        ctx, a, b, c = self.api()
        self.host.connect()
        self.kitty(self.window(6, ctx, a), self.window(7, ctx, b, host=None))
        with mock.patch.object(kr, "_run", side_effect=self.fake):
            with self.assertRaises(RuntimeError) as raised:
                actions.prune_window(ctx.id, a.id, self.host)
            self.assertEqual(str(raised.exception), "that window is open; close it first")
            actions.prune_window(ctx.id, b.id, self.host)  # open in a context of this machine: another window
        self.assertEqual(([w.id for t in self.there(ctx).tabs for w in t.windows], self.zmx_calls()), ([a.id, c.id], [f"kill {b.id}"]))

    def test_reattaching_refuses_what_is_open_or_not_open_on_that_machine(self) -> None:
        ctx, a, b, c = self.api()
        self.host.connect()
        self.kitty(self.window(6, ctx, a), self.window(7, ctx, b, host=None))
        with mock.patch.object(kr, "_run", side_effect=self.fake):
            with self.assertRaises(RuntimeError) as raised:
                kr.reattach_window(ctx.id, a.id, self.host)
            self.assertEqual(str(raised.exception), "that window is already open")
            with self.assertRaises(RuntimeError) as raised:
                kr.reattach_window(ctx.id, c.id, hosts.Ssh("other.example"))  # nothing of that machine is open
            self.assertIn("isn't open", str(raised.exception))
        self.assertEqual((self.launches(), self.there(ctx)), ([], ctx))

    def test_without_a_connection_nothing_is_killed_pruned_or_reattached_and_nothing_logs_in(self) -> None:
        ctx, a, b, c = self.api()
        self.kitty(self.window(6, ctx, a))
        with mock.patch.object(kr, "_run", side_effect=self.fake):
            for act in (lambda: actions.kill_context(ctx.id, 5, self.host), lambda: actions.prune_window(ctx.id, b.id, self.host),
                        lambda: kr.reattach_window(ctx.id, b.id, self.host), lambda: actions.detached_windows(kr.ls(), self.host)):
                with self.assertRaises(hosts.HostError) as raised:
                    act()
                self.assertEqual(str(raised.exception), "build.example: not connected")
        self.assertEqual((self.there(ctx), self.closed(), self.launches(), self.log.read_text()), (ctx, [], [], ""))

    def test_changes_to_a_host_s_store_are_made_holding_its_lock(self) -> None:
        import contextlib

        ctx, a, b, c = self.api()
        self.host.connect()
        self.kitty(self.window(6, ctx, a))
        real, held, inside, outside = hosts.Ssh.exclusive, [0], [], []

        @contextlib.contextmanager
        def noted(host):
            with real(host):
                held[0] += 1
                try:
                    yield
                finally:
                    held[0] -= 1

        def checked(method, what):
            def run(host, *args):
                (inside if held[0] else outside).append(what)
                return method(host, *args)
            return run

        with mock.patch.object(hosts.Ssh, "exclusive", noted), mock.patch.object(kr, "_run", side_effect=self.fake), \
                mock.patch.object(hosts.Ssh, "write", checked(hosts.Ssh.write, "write")), \
                mock.patch.object(hosts.Ssh, "delete", checked(hosts.Ssh.delete, "delete")):
            actions.prune_window(ctx.id, c.id, self.host)
            kr.reattach_window(ctx.id, b.id, self.host)
            actions.kill_context(ctx.id, 5, self.host)
        self.assertEqual((inside, outside), (["write", "write", "delete"], []))


class LostConnectionTests(_SshTest):
    """A connection that is lost: the keepalive, what a window of a remote context does, and the picker's way back."""

    def setUp(self) -> None:
        super().setUp()
        base = pathlib.Path(self._base.name)
        self.calls, self.drop, self.refuse, self.silent = base / "zmx_calls", base / "drop", base / "refuse", base / "silent"
        # A stand-in zmx on the "other machine". With the file `drop`, the connection is lost
        # while it runs: the shared connection's socket goes and ssh ends with 255. With
        # `refuse`, ssh ends with 255 and the connection stays open.
        self.remote_program(
            "opt/bin/zmx",
            f'echo "$1 $2" >> "{self.calls}"\n'
            f'if [ -e "{self.drop}" ]; then rm "{self.drop}" "{self.host._control_path()}"; exit 255; fi\n'
            f'if [ -e "{self.refuse}" ]; then rm "{self.refuse}"; exit 255; fi\n'
            "exit 0",
        )
        self.use_config({"zmxPath": {"hosts": {"build.example": "~/opt/bin/zmx"}}})
        for name, value in (("WINDOW_POLL_SECONDS", 0.1), ("ANSWER_TIMEOUT", 0.3)):
            patched = mock.patch.object(hosts, name, value)
            patched.start()
            self.addCleanup(patched.stop)
        silent = mock.patch.dict(os.environ, {"FAKE_SSH_SILENT": str(self.silent)})
        silent.start()
        self.addCleanup(silent.stop)

    # ---- helpers

    def attaches(self) -> list[str]:
        return self.calls.read_text().splitlines() if self.calls.exists() else []

    def window(self, stdin: int = subprocess.DEVNULL) -> subprocess.Popen:
        """Start what a kitty window of the remote context runs."""
        argv, _ = self.host.attach_command("win-11111111", None)
        process = subprocess.Popen(argv, stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        process.seen = b""

        def end() -> None:
            if process.poll() is None:
                process.kill()
            process.wait()
            process.stdout.close()

        self.addCleanup(end)
        return process

    def until(self, process: subprocess.Popen, text: str) -> None:
        """Read what the window prints until `text` has appeared."""
        import select

        deadline = time.monotonic() + 15
        while text.encode() not in process.seen and time.monotonic() < deadline:
            if select.select([process.stdout], [], [], 0.1)[0]:
                chunk = os.read(process.stdout.fileno(), 4096)
                if not chunk:
                    break
                process.seen += chunk
        self.assertIn(text.encode(), process.seen)

    def finish(self, process: subprocess.Popen) -> tuple[int, str]:
        """Wait for the window's command to end: (its status, everything it printed)."""
        rest, _ = process.communicate(timeout=15)
        return process.returncode, (process.seen + rest).decode()

    def login_options(self) -> list[str]:
        with mock.patch.object(hosts, "_run_as_terminal_job") as job, mock.patch.object(hosts.Ssh, "connected", return_value=True):
            self.host.connect()
        (argv,) = job.call_args[0]
        return [argv[i + 1] for i, word in enumerate(argv) if word == "-o"]

    def run_menu(self, command: str, ui: "ScriptedUI") -> bool:
        from contexts import menu

        with mock.patch.object(kr, "_run", side_effect=FakeKitty([{"id": 1, "tabs": [{"id": 2, "windows": [{"id": 5, "user_vars": {}}]}]}])):
            return menu.run(command, menu.Caller(anchor=5, self_id=8), ui.as_ui())

    GONE = "The connection to build.example is gone. The session keeps running on that machine."
    LAST_LINE = "ctrl+c closes this window."

    # ---- the keepalive on the shared connection

    def test_the_login_sets_a_keepalive_when_the_user_s_ssh_config_sets_none(self) -> None:
        self.assertEqual(self.login_options()[-2:], ["ServerAliveInterval=30", "ServerAliveCountMax=4"])
        self.assertEqual(self.log.read_text(), "")  # asking ssh for its settings contacted nothing

    def test_asking_ssh_for_its_settings_reads_nothing_and_connects_to_nothing(self) -> None:
        asked = []

        def run(argv, **how):
            asked.append((argv, how))
            return subprocess.CompletedProcess(argv, 0, stdout="serveraliveinterval 0\n", stderr="")

        with mock.patch.object(hosts.subprocess, "run", side_effect=run):
            self.assertEqual(len(self.host._keepalive()), 4)
        self.assertEqual(
            asked,
            [([hosts.ssh_bin(), "-G", "--", "build.example"], {"stdin": subprocess.DEVNULL, "capture_output": True, "text": True, "timeout": 5})],
        )

    def test_the_user_s_own_keepalive_is_left_alone(self) -> None:
        with mock.patch.dict(os.environ, {"FAKE_SSH_SETTINGS": "user me\nserveraliveinterval 60\nserveralivecountmax 3\n"}):
            options = self.login_options()
        self.assertEqual([o.split("=")[0] for o in options], ["ControlPath", "ControlMaster", "ControlPersist"])

    def test_when_ssh_cannot_say_what_its_settings_are_the_keepalive_is_set(self) -> None:
        for env in (
            {"FAKE_SSH_SETTINGS": "serveraliveinterval 60\n", "FAKE_SSH_SETTINGS_STATUS": "255"},
            {"FAKE_SSH_SETTINGS": ""},
            {"FAKE_SSH_SETTINGS": "words\n\n   \nserveraliveinterval\n"},
        ):
            with self.subTest(env=env), mock.patch.dict(os.environ, env):
                self.assertEqual(self.login_options()[-2:], ["ServerAliveInterval=30", "ServerAliveCountMax=4"])
        for failure in (subprocess.TimeoutExpired("ssh", 5), FileNotFoundError("ssh")):
            with self.subTest(failure=failure), mock.patch.object(hosts.subprocess, "run", side_effect=failure):
                self.assertEqual(self.login_options()[-2:], ["ServerAliveInterval=30", "ServerAliveCountMax=4"])

    # ---- a window of a remote context

    def test_what_a_window_runs_is_this_machine_s_sh_around_the_ssh_that_attaches(self) -> None:
        argv, start_in = self.host.attach_command("win-11111111", "/some/where")
        self.assertIsNone(start_in)
        self.assertEqual((argv[:2], argv[3]), (["/bin/sh", "-c"], "sh"))
        self.assertEqual(argv[4:], self.host._attach_argv("win-11111111", "/some/where"))
        # The only other program it starts asks the local ssh whether the shared connection is open.
        self.assertIn(shlex.join(self.host._ssh("-O", "check")) + " > /dev/null 2>&1", argv[2])
        self.assertEqual(argv[2].count(hosts.ssh_bin()), 2)

    def test_when_the_shell_there_is_left_the_window_ends_and_says_nothing(self) -> None:
        self.host.connect()
        code, printed = self.finish(self.window())
        self.assertEqual((code, printed, self.attaches()), (0, "", ["attach win-11111111"]))

    def test_a_zmx_that_is_missing_there_ends_the_window_at_once(self) -> None:
        self.use_config({"zmxPath": {"hosts": {"build.example": "/nonexistent/zmx"}}})
        self.host.connect()
        code, printed = self.finish(self.window())
        self.assertEqual(code, 127)
        self.assertNotIn("[contexts]", printed)

    def test_when_the_connection_is_lost_the_window_waits_and_attaches_again_once_it_is_back(self) -> None:
        for shell in ("sh", "bash", "dash"):
            with self.subTest(shell=shell):
                if not shutil.which(shell):
                    self.skipTest(f"{shell} is not installed")
                self.calls.unlink(missing_ok=True)
                with mock.patch.object(hosts, "LOCAL_SH", shutil.which(shell)):
                    self.host.connect()
                    logins = self.logged("LOGIN")
                    self.drop.touch()
                    window = self.window()
                    self.until(window, self.LAST_LINE)
                    time.sleep(0.5)  # it looks for the connection several times meanwhile
                    # It waits: it has not ended, has not tried again, and has not logged in.
                    self.assertEqual((window.poll(), self.attaches(), self.logged("LOGIN")), (None, ["attach win-11111111"], logins))
                    self.host.connect()
                    code, printed = self.finish(window)
                self.assertEqual((code, self.attaches()), (0, ["attach win-11111111"] * 2))
                self.assertIn(self.GONE, printed)
                self.assertIn("Connect again from the picker's Remote hosts, and this window attaches to it again.", printed)
                self.assertEqual(printed.count("[contexts]"), 1)
                self.host.disconnect()

    def test_with_no_connection_when_the_window_starts_it_waits_too(self) -> None:
        window = self.window()
        self.until(window, self.LAST_LINE)
        self.assertEqual((self.attaches(), self.log.read_text()), ([], ""))  # nothing ran there, and nothing logged in
        self.host.connect()
        self.assertEqual(self.finish(window)[0], 0)
        self.assertEqual(self.attaches(), ["attach win-11111111"])

    def test_the_terminal_is_put_back_to_plain_keys_before_the_message(self) -> None:
        # A program in the session may have asked for other key codes, the mouse or the second
        # screen, and it never got to undo that. ctrl+c must reach the window that waits.
        window = self.window()
        self.until(window, self.LAST_LINE)
        reset = "\x1b[?1049l\x1b[=0u\x1b[?1000;1002;1003;1006;1004;2004l\x1b[?25h\x1b[0m"
        self.assertTrue(window.seen.decode().startswith(reset + "\n[contexts] " + self.GONE), window.seen)

    def test_an_ssh_that_fails_at_once_on_an_open_connection_is_shown_and_tried_again_on_enter(self) -> None:
        self.host.connect()
        self.refuse.touch()
        code, printed = self.finish(self.window())  # nothing to read: nobody is there to press Enter
        self.assertEqual((code, self.attaches()), (255, ["attach win-11111111"]))
        self.assertIn("ssh ended at once with an error, though the connection to build.example is open.", printed)
        self.assertNotIn("is gone", printed)

        # Enter; and Enter after a backslash, which must not be read as a line that goes on.
        for typed in (b"\n", b"a\\\n"):
            with self.subTest(typed=typed):
                before = len(self.attaches())
                self.refuse.touch()
                read, write = os.pipe()
                self.addCleanup(os.close, read)
                self.addCleanup(os.close, write)
                window = self.window(stdin=read)
                self.until(window, "Enter tries again. ctrl+c closes this window.")
                time.sleep(0.3)
                self.assertEqual((window.poll(), len(self.attaches())), (None, before + 1))  # it waits for the key
                os.write(write, typed)
                self.assertEqual(self.finish(window)[0], 0)
                self.assertEqual(len(self.attaches()), before + 2)

    def test_an_ssh_that_had_run_for_a_while_is_started_again_without_asking(self) -> None:
        # The connection was lost, and by the time the window looks it is open again: the
        # picker has replaced it.
        self.host.connect()
        self.refuse.touch()
        with mock.patch.object(hosts, "WINDOW_AT_ONCE_SECONDS", 0):
            code, printed = self.finish(self.window())
        self.assertEqual((code, self.attaches()), (0, ["attach win-11111111"] * 2))
        self.assertNotIn("[contexts]", printed)

    def on_a_terminal(self, env: dict | None = None) -> tuple[subprocess.Popen, int, int]:
        """Start what a window runs on a terminal of its own, and wait until it says that the connection is gone.

        Returns the process, the side of the terminal a person types on, and the side the window reads.
        """
        import pty
        import select

        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        argv, _ = self.host.attach_command("win-11111111", None)
        process = subprocess.Popen(argv, stdin=slave, stdout=slave, stderr=slave, env=env)
        self.addCleanup(lambda: (process.poll() is None and process.kill(), process.wait()))
        shown, deadline = b"", time.monotonic() + 15
        while self.LAST_LINE.encode() not in shown and time.monotonic() < deadline:
            if select.select([master], [], [], 0.1)[0]:
                shown += os.read(master, 4096)
        self.assertIn(self.LAST_LINE.encode(), shown)
        return process, master, slave

    def test_keys_typed_while_the_window_waited_are_dropped(self) -> None:
        # They were not meant for the shell on the host, and would be typed into it on attaching.
        import fcntl
        import struct
        import termios

        def waiting(fd: int) -> int:
            return struct.unpack("i", fcntl.ioctl(fd, termios.FIONREAD, b"\0\0\0\0"))[0]

        process, master, slave = self.on_a_terminal()
        os.write(master, b"typed while waiting\n")
        time.sleep(0.3)
        self.assertGreater(waiting(slave), 0)  # the line is there to be read
        self.host.connect()
        self.assertEqual(process.wait(15), 0)
        self.assertEqual(self.attaches(), ["attach win-11111111"])
        self.assertEqual(waiting(slave), 0)

    def test_a_terminal_that_cannot_be_told_to_hand_over_its_keys_does_not_keep_the_window_from_attaching(self) -> None:
        # Reading what was typed would then wait for a whole line, with nobody there to type one.
        tools = pathlib.Path(self._base.name) / "tools"
        tools.mkdir()
        (tools / "stty").write_text(f'#!/bin/sh\ncase "$1" in -icanon) exit 1 ;; esac\nexec {shutil.which("stty")} "$@"\n')
        (tools / "stty").chmod(0o755)
        process, _, _ = self.on_a_terminal(env={**os.environ, "PATH": f"{tools}:{os.environ['PATH']}"})
        self.host.connect()
        self.assertEqual(process.wait(15), 0)
        self.assertEqual(self.attaches(), ["attach win-11111111"])

    # ---- a connection that is open and silent

    def test_a_host_that_answers_one_that_stays_silent_and_one_that_is_not_connected(self) -> None:
        self.host.connect()
        self.assertIs(self.host.answers(), True)
        self.silent.touch()
        started = time.monotonic()
        self.assertIs(self.host.answers(), False)
        self.assertLess(time.monotonic() - started, 2)  # the short wait, not the one for a command
        self.assertTrue(self.host.connected())  # ssh still calls the connection open
        self.host.disconnect()
        with self.assertRaises(hosts.HostError) as raised:
            self.host.answers()
        self.assertEqual(str(raised.exception), "build.example: not connected")

    def test_no_answer_to_a_command_says_how_to_get_the_connection_back(self) -> None:
        with mock.patch.object(hosts.subprocess, "run", side_effect=subprocess.TimeoutExpired("ssh", 15)):
            with self.assertRaises(hosts.NoAnswer) as raised:
                storage.scan(self.host)
        self.assertEqual(
            str(raised.exception),
            "build.example: no answer after 15 seconds. If its connection has gone, connect again from the picker's Remote hosts.",
        )
        self.assertIsInstance(raised.exception, hosts.HostError)

    CONNECTING = "Connecting to build.example. Your security key may ask for a touch. ctrl+c gives up."

    def test_the_picker_asks_before_it_replaces_a_connection_that_does_not_answer(self) -> None:
        hosts.add("devbox", "build.example")
        self.remote_context("api")
        self.host.connect()
        self.silent.touch()
        ui = ScriptedUI(picks=[(None, 1), None], confirms=[True])
        self.assertTrue(self.run_menu("hosts", ui))
        self.assertEqual(
            ui.asked, [f"build.example has not answered for {hosts.ANSWER_TIMEOUT:.0f} seconds. Close its connection and log in again?"]
        )
        self.assertEqual((ui.said, self.logged("LOGIN")), ([self.CONNECTING], 2))
        self.assertEqual(len(ui.items[1]), 2)  # the host's contexts, read over the new connection

    def test_declining_leaves_the_connection_as_it_is_and_the_picker_open(self) -> None:
        # A host that is only slow has a connection that works, with windows on it.
        hosts.add("devbox", "build.example")
        self.host.connect()
        self.silent.touch()
        ui = ScriptedUI(picks=[(None, 1)], confirms=[False])
        self.assertFalse(self.run_menu("hosts", ui))  # False keeps the picker's tab open
        self.assertEqual(ui.said, ["Failed: build.example: no answer. Its connection was left open."])
        self.assertEqual((self.logged("LOGIN"), self.host.connected()), (1, True))

    def test_every_picker_command_for_a_host_asks_about_a_connection_that_does_not_answer(self) -> None:
        hosts.add("devbox", "build.example")
        for command in ("new_context", "rename_context", "kill_context", "detached"):
            with self.subTest(command=command):
                self.host.connect()
                logins = self.logged("LOGIN")
                self.silent.touch()
                ui = ScriptedUI(picks=[(None, 1)], asks=[None], confirms=[True])
                self.assertTrue(self.run_menu(command, ui))
                self.assertIn("has not answered", ui.asked[0])
                self.assertEqual(self.logged("LOGIN"), logins + 1)
                self.host.disconnect()

    def test_a_connection_that_ended_just_now_is_logged_in_to_again_without_a_question(self) -> None:
        # Between "is it open" and "does the host answer", ssh closed it: its keepalive gave up, or it was idle too long.
        hosts.add("devbox", "build.example")
        self.host.connect()

        def ended(host: hosts.Ssh) -> bool:
            host.disconnect()
            raise hosts.HostError("build.example: not connected")

        ui = ScriptedUI(picks=[(None, 1), None])
        with mock.patch.object(hosts.Ssh, "answers", ended):
            self.assertTrue(self.run_menu("hosts", ui))
        self.assertEqual((ui.asked, ui.said, self.logged("LOGIN")), ([], [self.CONNECTING], 2))

    def test_another_failure_on_an_open_connection_is_reported_and_nothing_logs_in(self) -> None:
        hosts.add("devbox", "build.example")
        self.host.connect()
        refused = hosts.HostError("build.example: the host allows no more sessions on one connection (MaxSessions in its sshd_config)")
        ui = ScriptedUI(picks=[(None, 1)])
        with mock.patch.object(hosts.Ssh, "answers", side_effect=refused):
            self.assertFalse(self.run_menu("hosts", ui))
        self.assertEqual(ui.said, [f"Failed: {refused}"])
        self.assertEqual((self.logged("LOGIN"), self.host.connected()), (1, True))

    def test_a_connection_that_answers_is_kept_and_asked_once(self) -> None:
        hosts.add("devbox", "build.example")
        self.host.connect()
        runs = self.logged("RUN")
        ui = ScriptedUI(picks=[(None, 1), None])
        self.assertTrue(self.run_menu("hosts", ui))
        self.assertEqual((ui.said, self.logged("LOGIN")), ([], 1))
        self.assertEqual(self.logged("RUN"), runs + 2)  # the question whether it answers, and the list


class RemoteSelfTestTests(_SshTest):
    """The self-test's offer to test a remote host too: which hosts it tests, and that it never logs in."""

    def setUp(self) -> None:
        super().setUp()
        self.selftest = load_kitten("context_selftest.py")

    def offer(self, answers: list[str]) -> tuple[list[tuple[str, str]], list[str], str]:
        """Run the offer with scripted answers: (the hosts chosen, the questions asked, what was printed)."""
        import contextlib

        asked: list[str] = []

        def ask(question: str) -> str:
            asked.append(question)
            return answers.pop(0)

        with contextlib.redirect_stdout(io.StringIO()) as printed:
            chosen = self.selftest["remote_hosts"](ask)
        return [(label, machine.address) for label, machine in chosen], asked, printed.getvalue()

    QUESTION = "\nAlso test the remote host 'devbox' (build.example)? It makes a throwaway context there and removes it. [y/N] "

    def test_with_no_host_saved_nothing_is_asked_or_said(self) -> None:
        self.assertEqual(self.offer([]), ([], [], ""))

    def test_a_host_that_is_not_connected_is_named_and_neither_asked_about_nor_logged_in_to(self) -> None:
        hosts.add("devbox", "build.example")
        chosen, asked, printed = self.offer([])
        self.assertEqual((chosen, asked), ([], []))
        self.assertEqual(
            printed,
            "\nRemote host 'devbox' (build.example) is not connected, so it is not tested.\n"
            "To test it too: connect to it with ctrl+s, w, h, then run this again.\n",
        )
        self.assertEqual(self.log.read_text(), "")  # no login, and nothing ran there

    def test_a_connected_host_is_tested_only_when_the_answer_is_y(self) -> None:
        hosts.add("devbox", "build.example")
        self.host.connect()
        before = self.log.read_text()
        for answer, tested in (("y", True), ("Y", True), (" y \n", True), ("", False), ("n", False), ("yes", False), ("no", False)):
            with self.subTest(answer=answer):
                chosen, asked, printed = self.offer([answer])
                self.assertEqual(chosen, [("devbox", "build.example")] if tested else [])
                self.assertEqual((asked, printed), ([self.QUESTION], ""))
        self.assertEqual(self.log.read_text(), before)  # asking logs in to nothing and runs nothing there

    def test_each_connected_host_is_asked_about_in_the_order_of_the_names(self) -> None:
        hosts.add("b-host", "other.example")
        hosts.add("A-host", "build.example")
        hosts.add("c-host", "third.example")  # not connected
        self.host.connect()
        hosts.Ssh("other.example").connect()
        chosen, asked, printed = self.offer(["n", "y"])
        self.assertEqual(chosen, [("b-host", "other.example")])
        self.assertEqual([q.split("'")[1] for q in asked], ["A-host", "b-host"])
        self.assertIn("Remote host 'c-host' (third.example) is not connected", printed)
        self.assertEqual(self.logged("LOGIN"), 2)  # the two logins above, and none by the offer

    def test_a_damaged_list_of_hosts_is_said_and_no_host_is_tested(self) -> None:
        hosts.LOCAL.write(hosts.HOSTS_FILE, "{ truncated")
        chosen, asked, printed = self.offer([])
        self.assertEqual((chosen, asked), ([], []))
        self.assertTrue(printed.startswith("\nRemote hosts are not tested: hosts.json: "), printed)

    def run_main(self, me: int | None, chosen: list, check_remote) -> tuple[list, str]:
        """Run the self-test's main with its parts replaced: (the checks recorded, what was printed)."""
        import contextlib

        offered = []

        def remote_hosts(ask):
            offered.append(ask)
            return chosen

        self.selftest.update(run=lambda: me, remote_hosts=remote_hosts, check_remote=check_remote)
        self.selftest["RESULTS"].clear()
        with contextlib.redirect_stdout(io.StringIO()) as printed, mock.patch("builtins.input", side_effect=EOFError), \
                open(os.devnull) as nothing, mock.patch.object(sys, "stdin", nothing):
            self.selftest["main"]([])
        self.offered = offered
        return list(self.selftest["RESULTS"]), printed.getvalue()

    def test_no_remote_host_is_offered_when_this_window_cannot_control_kitty(self) -> None:
        results, _ = self.run_main(None, [("devbox", self.host)], lambda *a: self.fail("a remote host was tested"))
        self.assertEqual((results, self.offered), ([], []))

    def test_each_host_agreed_to_is_checked_with_this_window_and_a_failure_on_one_does_not_stop_the_next(self) -> None:
        other = hosts.Ssh("other.example")
        seen = []

        def check_remote(label, machine, me):
            seen.append((label, machine.address, me))
            if label == "first":
                raise hosts.HostError("build.example: not connected")
            self.selftest["check"](f"remote {label}: a check", True)

        results, printed = self.run_main(7, [("first", self.host), ("second", other)], check_remote)
        self.assertEqual(seen, [("first", "build.example", 7), ("second", "other.example", 7)])
        self.assertEqual(results, [("remote first: its checks ran to completion", False), ("remote second: a check", True)])
        self.assertIn("FAIL  remote first: its checks ran to completion   (HostError('build.example: not connected'))", printed)
        self.assertIn("\n1/2 checks passed\n", printed)
        self.assertEqual(self.offered, [self.selftest["ask"]])

    def test_the_question_is_answered_with_nothing_when_nobody_can_type(self) -> None:
        with open(os.devnull) as nothing, mock.patch.object(sys, "stdin", nothing):  # not this test run's own terminal
            with mock.patch("builtins.input", side_effect=EOFError):
                self.assertEqual(self.selftest["ask"]("question? "), "")
            with mock.patch("builtins.input", return_value="y") as typed:
                self.assertEqual(self.selftest["ask"]("question? "), "y")
        typed.assert_called_once_with("question? ")

    def ask_on_a_terminal(self, holds_terminal: bool, typed_ahead: bytes, answer: bytes) -> str:
        """Run the self-test's ask() in a process that leads a session on a terminal of its own, as in a kitty tab.

        typed_ahead: keys typed before the process starts. answer: typed once the question is on the screen.
        holds_terminal False: ask() runs in a background job of that session, and reading the terminal is replaced.
        Returns what ask() returned, as text; "stopped" if the system stopped the process that asked.
        """
        import fcntl
        import pty
        import select
        import termios

        script = (
            "import builtins, os, signal, sys\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "path = os.path.join(sys.argv[1], 'context_selftest.py')\n"
            "g = {'__name__': 'kitten'}\n"
            "exec(compile(open(path).read(), path, 'exec'), g)\n"
            "if sys.argv[2] == 'background':\n"
            # A job in the background, as a shell would start it: a process group of its own,
            # whose parent is in the same session and holds the terminal. (Without such a
            # parent the system refuses a change to the terminal instead of stopping the process.)
            "    builtins.input = lambda question: 'not read'\n"
            "    job = os.fork()\n"
            "    if job == 0:\n"
            "        os.setpgid(0, 0); signal.signal(signal.SIGTTOU, signal.SIG_DFL)\n"
            "        open(sys.argv[3], 'w').write(repr(g['ask']('question? ')))\n"
            "        os._exit(0)\n"
            "    _, status = os.waitpid(job, os.WUNTRACED)\n"
            "    if os.WIFSTOPPED(status):\n"
            "        open(sys.argv[3], 'w').write('stopped')\n"
            "        os.kill(job, signal.SIGKILL); os.waitpid(job, 0)\n"
            "    sys.exit(0)\n"
            "open(sys.argv[3], 'w').write(repr(g['ask']('question? ')))\n"
        )
        master, slave = pty.openpty()
        self.addCleanup(os.close, slave)
        self.addCleanup(os.close, master)  # first: closing it ends whatever is left on the terminal

        def lead_a_session() -> None:
            os.setsid()
            fcntl.ioctl(slave, termios.TIOCSCTTY, 0)

        os.write(master, typed_ahead)
        result = pathlib.Path(self._base.name) / "answer"  # not the terminal: the question is printed there
        result.unlink(missing_ok=True)
        process = subprocess.Popen(
            [sys.executable, "-B", "-c", script, str(CONFIG_DIR), "foreground" if holds_terminal else "background", str(result)],
            stdin=slave, stdout=slave, stderr=slave, preexec_fn=lead_a_session,
            env={**os.environ, "KITTY_CONFIG_DIRECTORY": str(CONFIG_DIR)},
        )
        try:
            if holds_terminal:
                shown, deadline = b"", time.monotonic() + 15
                while b"question? " not in shown and time.monotonic() < deadline:
                    if select.select([master], [], [], 0.1)[0]:
                        shown += os.read(master, 1024)
                self.assertIn(b"question? ", shown)  # the question is on the screen before the answer is typed
                os.write(master, answer)
            process.wait(timeout=15)
            return result.read_text() if result.exists() else f"ended with status {process.returncode} and no answer"
        except subprocess.TimeoutExpired:
            return "stopped"
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()

    def test_keys_typed_before_the_question_do_not_answer_it(self) -> None:
        # The checks before the question run for a while. A "y" typed meanwhile must not agree unseen.
        self.assertEqual(self.ask_on_a_terminal(True, typed_ahead=b"y\n", answer=b"n\n"), "'n'")
        self.assertEqual(self.ask_on_a_terminal(True, typed_ahead=b"", answer=b"y\n"), "'y'")

    def test_a_self_test_that_does_not_hold_its_terminal_is_not_stopped_by_the_question(self) -> None:
        # Only the process group that holds a terminal may change it. Any other is stopped when it tries.
        self.assertEqual(self.ask_on_a_terminal(False, typed_ahead=b"y\n", answer=b""), "'not read'")

    def test_the_sessions_of_a_host_are_listed_by_name_and_a_failure_is_not_taken_for_none(self) -> None:
        calls = pathlib.Path(self._base.name) / "list_calls"
        self.remote_program("opt/bin/zmx", f'echo "$*" >> "{calls}"\nprintf "win-0000000a\\nwin-0000000b\\n"')
        self.use_config({"zmxPath": {"hosts": {"build.example": "~/opt/bin/zmx"}}})
        self.host.connect()
        sessions = self.selftest["remote_sessions"]
        self.assertEqual(sessions(self.host), {"win-0000000a", "win-0000000b"})
        self.assertEqual(calls.read_text(), "list --short\n")
        self.assertNotIn("win-0000000", sessions(self.host))  # names, not a text that holds them
        self.remote_program("opt/bin/zmx", "exit 0")  # no session at all: zmx prints nothing and succeeds
        self.assertEqual(sessions(self.host), set())
        self.remote_program("opt/bin/zmx", 'echo "error: no socket directory" >&2\nexit 1')
        with self.assertRaises(hosts.HostError) as raised:
            sessions(self.host)
        self.assertEqual(str(raised.exception), "build.example: the zmx sessions could not be listed: error: no socket directory")
        self.host.disconnect()
        with self.assertRaises(hosts.HostError):  # not connected: not "no sessions"
            sessions(self.host)


class LocalSelfTestTests(_StoreTest):
    """The self-test's local zmx liveness helper: exact session matching and explicit failure reporting."""

    def setUp(self) -> None:
        super().setUp()
        self.selftest = load_kitten("context_selftest.py")

    def test_zmx_alive_raises_on_zmx_list_failure(self) -> None:
        zmx_alive = self.selftest["zmx_alive"]
        fake_argv = lambda *args: ["/fake/zmx", *args]
        failed = subprocess.CompletedProcess(
            ["/fake/zmx", "list", "--short"],
            1,
            stdout="",
            stderr="error: no socket directory\n",
        )
        with mock.patch.object(hosts.LOCAL, "zmx_argv", side_effect=fake_argv), \
                mock.patch.object(self.selftest["subprocess"], "run", return_value=failed):
            with self.assertRaises(
                (hosts.HostError, RuntimeError, OSError),
                msg="L-014: zmx_alive silently returned False on zmx list error",
            ):
                zmx_alive("win-00000001")

        empty = subprocess.CompletedProcess(["/fake/zmx", "list", "--short"], 0, stdout="", stderr="")
        with mock.patch.object(hosts.LOCAL, "zmx_argv", side_effect=fake_argv), \
                mock.patch.object(self.selftest["subprocess"], "run", return_value=empty):
            self.assertFalse(zmx_alive("win-00000001"))

    def test_zmx_alive_rejects_substring_match_when_another_session_contains_id(self) -> None:
        zmx_alive = self.selftest["zmx_alive"]
        fake_argv = lambda *args: ["/fake/zmx", *args]
        superstring = subprocess.CompletedProcess(
            ["/fake/zmx", "list", "--short"],
            0,
            stdout="win-000000010\n",
            stderr="",
        )
        with mock.patch.object(hosts.LOCAL, "zmx_argv", side_effect=fake_argv), \
                mock.patch.object(self.selftest["subprocess"], "run", return_value=superstring):
            self.assertFalse(
                zmx_alive("win-00000001"),
                "L-014: zmx_alive matched substring instead of exact session",
            )
            self.assertTrue(zmx_alive("win-000000010"))

    def test_run_kill_zmx_check_does_not_pass_vacuously_when_reopen_leaves_no_windows(self) -> None:
        # Step 6 of run(): if reopening after close fails so ctx_windows(ctx.id) is empty,
        # ids must not be empty and let `not any(zmx_alive(i) for i in ids)` pass vacuously
        # when the context's zmx sessions are still alive.
        import contextlib

        self.selftest["RESULTS"].clear()
        self.selftest["wait_for"] = lambda pred, timeout=8.0: bool(pred())
        self.selftest["check_plain_window_is_refused"] = lambda: None
        self.selftest["check_error_message"] = lambda me: None
        self.selftest["check_kittens"] = lambda: None
        self.selftest["check_picker"] = lambda me: None
        self.selftest["check_picker_commands"] = lambda: None
        self.selftest["check_tab_targeting"] = lambda ctx_id, first, me: None

        kitty = LiveFakeKitty()
        orig_open = kr.open_context
        open_calls = 0

        def fake_open_context(ctx, anchor=None, new_os_window=False):
            nonlocal open_calls
            open_calls += 1
            if open_calls == 1:
                return orig_open(ctx, anchor=anchor, new_os_window=new_os_window)
            if open_calls == 2:
                return "focused"
            # Third call is step 6 ("reopen after close"): simulate failure to reopen.
            return "opened"

        def fake_kill_context(ctx_id, anchor=None):
            # Simulate a broken kill that deletes store/windows without ending zmx sessions.
            storage.delete(ctx_id)
            return 3

        orig_close = kr.run_close

        def close_and_detach(kitty_win_id: int) -> None:
            uv = kitty.windows.get(kitty_win_id, {})
            ctx_id = uv.get("kitty_context")
            win_id = uv.get("kitty_window")
            orig_close(kitty_win_id)
            if ctx_id and win_id:
                actions.mark_closed(ctx_id, win_id)

        with contextlib.redirect_stdout(io.StringIO()), \
                mock.patch.object(hosts.LOCAL, "zmx_argv", side_effect=lambda *args: ["/fake/zmx", *args]), \
                mock.patch.object(kr, "self_window_id", return_value=5), \
                mock.patch.object(kr, "_run", side_effect=kitty), \
                mock.patch.object(kr, "open_context", side_effect=fake_open_context), \
                mock.patch.object(kr, "run_close", side_effect=close_and_detach), \
                mock.patch.object(actions, "kill_context", side_effect=fake_kill_context), \
                mock.patch.dict(self.selftest, {"zmx_alive": lambda name: True}):
            self.selftest["run"]()

        results = dict(self.selftest["RESULTS"])
        self.assertFalse(results.get("reopen after close: three windows", True))
        if "kill: zmx sessions ended" in results:
            self.assertFalse(
                results["kill: zmx sessions ended"],
                "L-014: kill zmx check passed vacuously when reopen failed",
            )

    def test_run_returns_me_without_crashing_when_open_context_leaves_no_windows(self) -> None:
        # Step 1 of run(): if open_context produces no tagged kitty windows, run() must
        # record the failed open check, clean up the throwaway context, and return `me`
        # instead of crashing with IndexError (which would make main() record a crash and
        # skip offering remote host checks).
        import contextlib

        self.selftest["RESULTS"].clear()
        self.selftest["wait_for"] = lambda pred, timeout=8.0: bool(pred())
        self.selftest["check_plain_window_is_refused"] = lambda: None
        self.selftest["check_error_message"] = lambda me: None
        self.selftest["check_kittens"] = lambda: None
        self.selftest["check_picker"] = lambda me: None
        self.selftest["check_picker_commands"] = lambda: None

        kitty = LiveFakeKitty()
        crashed_index_error = False
        returned = None
        with contextlib.redirect_stdout(io.StringIO()), \
                mock.patch.object(hosts.LOCAL, "zmx_argv", side_effect=lambda *args: ["/fake/zmx", *args]), \
                mock.patch.object(kr, "self_window_id", return_value=5), \
                mock.patch.object(kr, "_run", side_effect=kitty), \
                mock.patch.object(kr, "open_context", return_value="opened"):
            try:
                returned = self.selftest["run"]()
            except IndexError:
                crashed_index_error = True

        self.assertFalse(
            crashed_index_error,
            "L-026: run() crashed with IndexError when open left no windows",
        )
        self.assertEqual(returned, 5)
        self.assertIn(("open: windows appear with kitty_context user var", False), self.selftest["RESULTS"])
        self.assertEqual(storage.list_all(), [])


class LiveFakeKitty:
    """A stand-in kitty that keeps the windows it is asked to launch, with their user variables, until they are closed."""

    def __init__(self) -> None:
        self.windows: dict[int, dict] = {5: {}}  # window 5: where the self-test runs
        self.on_launch = self.on_kitten = lambda *a: None
        self._next = 100

    def __call__(self, args: list[str]) -> str:
        if args[0] == "ls":
            return json.dumps([{"id": 1, "tabs": [{"id": 2, "windows": [{"id": k, "user_vars": v} for k, v in self.windows.items()]}]}])
        if args[0] == "launch":
            self._next += 1
            self.windows[self._next] = dict(word.split("=", 1) for flag, word in zip(args, args[1:]) if flag == "--var")
            self.on_launch(self.windows[self._next])
            return str(self._next)
        if args[0] == "close-window":
            self.windows.pop(int(args[2].split(":")[1]), None)
        if args[0] == "kitten":
            self.on_kitten()
        return ""


class RemoteSelfTestCleanupTests(_SshTest):
    """The self-test's checks on a remote host, when a step fails: what is left behind. Nothing, while the host can be reached."""

    def setUp(self) -> None:
        super().setUp()
        base = pathlib.Path(self._base.name)
        self.running, self.kills = base / "running", base / "kills"
        self.running.touch()
        # A stand-in zmx on the "other machine": it lists the names in a file, and `kill` takes a name out of it.
        zmx = (
            'case "$1" in\n'
            '  list) cat "R" ;;\n'
            '  kill) shift; for s in "$@"; do echo "$s" >> "K"; awk -v n="$s" \'$0 != n\' "R" > "R.new"; mv "R.new" "R"; done ;;\n'
            "esac"
        )
        self.remote_program("opt/bin/zmx", zmx.replace('"R', f'"{self.running}').replace('"K"', f'"{self.kills}"'))
        self.use_config({"zmxPath": {"hosts": {"build.example": "~/opt/bin/zmx"}}})
        self.host.connect()
        self.selftest = load_kitten("context_selftest.py")
        self.selftest["REMOTE_WAIT"] = 0.3
        self.kitty = LiveFakeKitty()
        self.kitty.on_launch = self.session_starts

    def session_starts(self, linked: dict) -> None:
        """A window was opened: its zmx session now runs on the host."""
        with self.running.open("a") as f:
            f.write(linked["kitty_window"] + "\n")

    def check_remote(self) -> str:
        """Run the remote checks from window 5. Returns what was printed (also kept when they raise)."""
        import contextlib

        with contextlib.redirect_stdout(io.StringIO()) as printed, mock.patch.object(kr, "_run", side_effect=self.kitty):
            try:
                self.selftest["check_remote"]("devbox", self.host, 5)
            finally:
                self.printed = printed.getvalue()
        return self.printed

    def results(self) -> list[tuple[str, bool]]:
        return [(name.replace("remote devbox: ", ""), ok) for name, ok in self.selftest["RESULTS"]]

    def left(self) -> tuple[list[str], str, dict]:
        """(the store files on the host, the sessions running there, the kitty windows here)."""
        return sorted(os.listdir(self.remote_store)), self.running.read_text(), self.kitty.windows

    def test_a_step_that_fails_ends_the_checks_and_everything_made_is_removed(self) -> None:
        printed = self.check_remote()  # the stand-in kitty runs no kitten, so the split never opens
        self.assertEqual([ok for _, ok in self.results()], [True] * 5 + [False])
        self.assertEqual(self.results()[-1][0], "the split key adds a window and records it on the host, in the background")
        self.assertEqual(self.left(), ([], "", {5: {}}))
        self.assertIn("cleanup: killed the leftover selftest context on build.example\n", printed)
        self.assertEqual(self.logged("LOGIN"), 1)

    def test_a_split_that_opened_and_was_never_recorded_has_its_session_ended_too(self) -> None:
        def a_split_that_is_not_recorded() -> None:
            self.kitty.windows[102] = {**self.kitty.windows[101], "kitty_window": "win-0000beef"}
            self.session_starts(self.kitty.windows[102])

        self.kitty.on_kitten = a_split_that_is_not_recorded
        printed = self.check_remote()
        self.assertFalse(self.results()[-1][1])
        self.assertEqual(self.left(), ([], "", {5: {}}))
        self.assertEqual(self.kills.read_text().splitlines()[-1], "win-0000beef")  # killing the context did not end it
        self.assertIn("cleanup: ended 1 leftover zmx session(s) on build.example\n", printed)

    def test_when_the_connection_goes_half_way_its_windows_are_closed_and_it_says_what_is_left_on_the_host(self) -> None:
        self.kitty.on_kitten = self.host.disconnect
        with self.assertRaises(hosts.HostError):
            self.check_remote()
        files, running, windows = self.left()
        (ctx_file,) = files  # the host could not be reached any more: the context and its session are still there
        self.assertEqual(windows, {5: {}})  # its window here is closed all the same
        self.assertIn(
            f"cleanup failed on build.example, remove by hand: the context {ctx_file[:-5]} (build.example: not connected)\n", self.printed
        )
        self.assertIn(f"cleanup failed on build.example, end by hand there: zmx kill {running.strip()} (", self.printed)
        self.assertIn("cleanup: closed a leftover window of the selftest context\n", self.printed)
        self.assertEqual(self.logged("LOGIN"), 1)  # it did not log in again to clean up

    def test_when_the_connection_drops_during_open_context_cleanup_lists_leftover_zmx_session(self) -> None:
        # Connection drops inside open_context() after launching the remote window (starting
        # its zmx session) and before storage.save(ctx, host) succeeds.
        def launch_and_drop(linked: dict) -> None:
            self.session_starts(linked)
            self.host.disconnect()

        self.kitty.on_launch = launch_and_drop
        with self.assertRaises(hosts.HostError):
            self.check_remote()
        files, running, windows = self.left()
        (ctx_file,) = files
        session = running.strip()
        self.assertTrue(session)
        self.assertEqual(windows, {5: {}})
        self.assertIn(
            f"cleanup failed on build.example, remove by hand: the context {ctx_file[:-5]} (build.example: not connected)\n",
            self.printed,
        )
        self.assertIn(
            f"cleanup failed on build.example, end by hand there: zmx kill {session} (",
            self.printed,
            "L-015: cleanup omitted leftover remote zmx kill instruction",
        )
        self.assertIn("cleanup: closed a leftover window of the selftest context\n", self.printed)
        self.assertEqual(self.logged("LOGIN"), 1)

    def test_when_remote_zmx_kill_exits_nonzero_cleanup_reports_failure_not_ended(self) -> None:
        # Stand-in remote zmx refuses to kill the unrecorded split session and leaves it running.
        zmx = (
            'case "$1" in\n'
            '  list) cat "R" ;;\n'
            '  kill)\n'
            '    shift; rc=0\n'
            '    for s in "$@"; do\n'
            '      echo "$s" >> "K"\n'
            '      if [ "$s" = "win-0000beef" ]; then\n'
            '        echo "cannot kill session" >&2\n'
            '        rc=1\n'
            '      else\n'
            '        awk -v n="$s" \'$0 != n\' "R" > "R.new"; mv "R.new" "R"\n'
            '      fi\n'
            '    done\n'
            '    exit "$rc"\n'
            '    ;;\n'
            "esac"
        )
        self.remote_program("opt/bin/zmx", zmx.replace('"R', f'"{self.running}').replace('"K"', f'"{self.kills}"'))

        def a_split_that_is_not_recorded() -> None:
            self.kitty.windows[102] = {**self.kitty.windows[101], "kitty_window": "win-0000beef"}
            self.session_starts(self.kitty.windows[102])

        self.kitty.on_kitten = a_split_that_is_not_recorded
        printed = self.check_remote()
        self.assertFalse(self.results()[-1][1])
        self.assertEqual(self.left(), ([], "win-0000beef\n", {5: {}}))
        self.assertEqual(self.kills.read_text().splitlines()[-1], "win-0000beef")
        self.assertNotIn(
            "cleanup: ended 1 leftover zmx session(s) on build.example\n",
            printed,
            "L-023: cleanup falsely reported failed zmx kill as ended",
        )
        self.assertIn(
            "cleanup failed on build.example, end by hand there: zmx kill win-0000beef",
            printed,
            "L-023: cleanup omitted manual zmx kill after non-zero exit",
        )

    def test_when_remote_store_file_is_missing_during_split_check_fails_cleanly(self) -> None:
        # Both when the split window never opens (only the eager detail argument calls there())
        # and when the split window opens (wait_for's lambda also calls there()), a missing
        # remote store file must fail the split check cleanly instead of crashing check_remote.
        for open_split in (False, True):
            with self.subTest(open_split=open_split):
                self.selftest["RESULTS"].clear()
                self.kitty = LiveFakeKitty()
                self.kitty.on_launch = self.session_starts

                def delete_remote_store(add_window: bool = open_split) -> None:
                    for name in os.listdir(self.remote_store):
                        os.unlink(self.remote_store / name)
                    if add_window:
                        self.kitty.windows[102] = {**self.kitty.windows[101], "kitty_window": "win-0000beef"}
                        self.session_starts(self.kitty.windows[102])

                self.kitty.on_kitten = delete_remote_store
                crashed = False
                try:
                    self.check_remote()
                except AttributeError:
                    crashed = True
                self.assertFalse(
                    crashed,
                    "L-018: check_remote crashed when remote store file was missing",
                )
                self.assertEqual([ok for _, ok in self.results()], [True] * 5 + [False])
                self.assertEqual(
                    self.results()[-1][0],
                    "the split key adds a window and records it on the host, in the background",
                )
                self.assertEqual(self.left(), ([], "", {5: {}}))

    def test_when_stored_remote_split_never_seen_open_survives_kill_cleanup_reports_it(self) -> None:
        # Stand-in remote zmx refuses to kill win-0000cafe, leaving it running after kill_context().
        zmx = (
            'case "$1" in\n'
            '  list) cat "R" ;;\n'
            '  kill)\n'
            '    shift; rc=0\n'
            '    for s in "$@"; do\n'
            '      echo "$s" >> "K"\n'
            '      if [ "$s" = "win-0000cafe" ]; then\n'
            '        echo "cannot kill session" >&2\n'
            '        rc=1\n'
            '      else\n'
            '        awk -v n="$s" \'$0 != n\' "R" > "R.new"; mv "R.new" "R"\n'
            '      fi\n'
            '    done\n'
            '    exit "$rc"\n'
            '    ;;\n'
            "esac"
        )
        self.remote_program("opt/bin/zmx", zmx.replace('"R', f'"{self.running}').replace('"K"', f'"{self.kills}"'))

        def a_split_stored_remotely_but_closed_before_poll() -> None:
            ctx_id = self.kitty.windows[101]["kitty_context"]
            ctx = storage.load(ctx_id, self.host)
            assert ctx is not None
            ctx.tabs[0].windows.append(Window("win-0000cafe", "shell", state=STATE_DETACHED))
            storage.save(ctx, self.host)
            self.session_starts({"kitty_window": "win-0000cafe"})

        self.kitty.on_kitten = a_split_stored_remotely_but_closed_before_poll
        printed = self.check_remote()
        self.assertFalse(self.results()[-1][1])
        self.assertEqual(self.left(), ([], "win-0000cafe\n", {5: {}}))
        self.assertIn(
            "cleanup failed on build.example, end by hand there: zmx kill win-0000cafe",
            printed,
            "L-027: cleanup omitted leftover stored remote zmx session",
        )
        self.assertGreaterEqual(
            self.kills.read_text().splitlines().count("win-0000cafe"),
            2,
            "L-027: cleanup did not retry zmx kill for stored remote session",
        )


if __name__ == "__main__":
    unittest.main()

