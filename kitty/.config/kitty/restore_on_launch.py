"""Startup restore (opt-in): reopen the contexts that were open last time, one OS window each.

Enabled by a `startup_session` line in kitty.conf that runs this file. See DESIGN.md.
It runs in a kitty window and drives kitty with `kitten @`, so contexts/startup.session
launches that window with --allow-remote-control.
"""

from __future__ import annotations

import os
import sys

# Kitty runs kitten sources with exec(), so __file__ is undefined. Use the config dir.
_HERE = os.environ.get("KITTY_CONFIG_DIRECTORY") or os.path.expanduser(
    "~/.config/kitty"
)
if _HERE not in sys.path:  # kittens may not have their own dir on sys.path
    sys.path.insert(0, _HERE)

from contexts import kitty_remote, storage  # noqa: E402
from contexts.kitten_util import quiet  # noqa: E402


def main(args: list[str]) -> str:
    errors: list[str] = []
    for ctx_id in storage.load_open_ids():
        name = ctx_id
        try:  # keep going: one broken context should not block the rest
            ctx = storage.load(ctx_id)  # raises for a damaged file
            if ctx is None:
                continue
            name = ctx.label
            kitty_remote.open_context(ctx, anchor=None, new_os_window=True)
        except Exception as e:
            errors.append(f"{name}: {e}")
    if errors:
        print("Some contexts failed to restore:")
        for e in errors:
            print(f"  {e}")
        try:
            input("\nPress Enter to close.")
        except EOFError:
            pass
    return ""


main = quiet(main)


if __name__ == "__main__":
    main(sys.argv[1:])

