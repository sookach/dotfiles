"""Kitty watcher for the picker's floating panel: no tab bar, and where the cursor starts.

See DESIGN.md, "The floating panel". tab_bar_min_tabs is one setting for every OS window, and it is 1 here, so the panel would show
a tab bar for its only tab. kitty has no documented way to hide it for one OS window; this sets
what kitty itself keeps for each. If a later kitty drops it, the tab bar shows again and nothing
else changes.
"""

from __future__ import annotations

import sys
from typing import Any


def on_resize(boss: Any, window: Any, data: dict[str, Any]) -> None:
    """Called when the window gets its first size, and on later changes."""
    try:
        tabs = boss.os_window_map[window.os_window_id]
        if not tabs.tab_bar_hidden:
            tabs.tab_bar_hidden = True  # first: resize() below ends up here again
            tabs.tab_bar.blank_rects = ()  # the ends of the bar, which kitty would go on painting
            tabs.mark_tab_bar_dirty()
            tabs.resize(only_tabs=True)
            # Where the prompts "context> " and "command> " will have it. It cannot be seen yet
            # (choose.first_cursor says why).
            window.screen.cursor.x, window.screen.cursor.y = 11, 1
    except Exception as e:
        print(f"panel_watcher on_resize: {e}", file=sys.stderr)
