"""Kitty watcher for the picker's floating panel: no tab bar, rounded corners. See DESIGN.md, "The floating panel".

kitty has no setting for either. If a later kitty or macOS drops what this uses, the panel shows
a tab bar or square corners again, and a line on kitty's stderr says why.
"""

from __future__ import annotations

import sys
from typing import Any

RADIUS = 10.0  # of the corners, in points; 0 leaves the window as kitty made it
BORDER = 1.0  # width of the line around the panel, in points


def on_resize(boss: Any, window: Any, data: dict[str, Any]) -> None:
    """Called when the window gets its first size, and on later changes."""
    if getattr(window, "ctx_panel_styled", False):
        return
    window.ctx_panel_styled = True  # first: hiding the tab bar ends up here again
    for style in (hide_tab_bar, round_corners):
        try:
            style(boss, window.os_window_id)
        except Exception as e:
            print(f"panel_watcher {style.__name__}: {e}", file=sys.stderr)


def hide_tab_bar(boss: Any, os_window_id: int) -> None:
    """tab_bar_min_tabs is one setting for every OS window. This is what kitty keeps for each."""
    tabs = boss.os_window_map[os_window_id]
    tabs.tab_bar_hidden = True
    tabs.mark_tab_bar_dirty()
    tabs.resize(only_tabs=True)


def round_corners(boss: Any, os_window_id: int) -> None:
    """macOS only: clip the window's content to rounded corners and draw a line along them.

    The line has the color kitty gives the border of an active window.
    """
    if sys.platform != "darwin" or RADIUS <= 0:
        return
    from kitty.fast_data_types import cocoa_window_id, get_options

    color = get_options().active_border_color
    rgb = (color.red / 255, color.green / 255, color.blue / 255) if color is not None else None
    style_cocoa_window(cocoa_window_id(os_window_id), RADIUS, BORDER, rgb)


def style_cocoa_window(number: int, radius: float, border: float, rgb: tuple[float, float, float] | None) -> None:
    """The Objective-C calls, on the window with this window number. Runs on kitty's main thread, as AppKit wants."""
    import ctypes
    from ctypes import c_bool, c_char_p, c_double, c_long, c_void_p

    objc = ctypes.CDLL("/usr/lib/libobjc.A.dylib")
    objc.objc_getClass.restype, objc.objc_getClass.argtypes = c_void_p, [c_char_p]
    objc.sel_registerName.restype, objc.sel_registerName.argtypes = c_void_p, [c_char_p]
    address = ctypes.cast(objc.objc_msgSend, c_void_p).value

    def send(target: int | None, selector: str, *args: Any, types: tuple = (), returns: Any = None) -> Any:
        # Each call is made with the exact types of its method: a wrong one can crash kitty.
        if not target:
            raise RuntimeError(f"nothing to send {selector} to")
        return ctypes.CFUNCTYPE(returns, c_void_p, c_void_p, *types)(address)(
            target, objc.sel_registerName(selector.encode()), *args
        )

    app = send(objc.objc_getClass(b"NSApplication"), "sharedApplication", returns=c_void_p)
    window = send(app, "windowWithWindowNumber:", number, types=(c_long,), returns=c_void_p)
    view = send(window, "contentView", returns=c_void_p)
    send(view, "setWantsLayer:", True, types=(c_bool,))
    layer = send(view, "layer", returns=c_void_p)
    send(layer, "setCornerRadius:", radius, types=(c_double,))
    send(layer, "setMasksToBounds:", True, types=(c_bool,))
    send(window, "setOpaque:", False, types=(c_bool,))  # or what is cut off is drawn black
    if rgb is None or border <= 0:
        return
    graphics = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
    graphics.CGColorCreateGenericRGB.restype, graphics.CGColorCreateGenericRGB.argtypes = c_void_p, [c_double] * 4
    graphics.CGColorRelease.restype, graphics.CGColorRelease.argtypes = None, [c_void_p]
    line = graphics.CGColorCreateGenericRGB(*rgb, 1.0)
    send(layer, "setBorderColor:", line, types=(c_void_p,))
    send(layer, "setBorderWidth:", border, types=(c_double,))
    graphics.CGColorRelease(line)  # the layer keeps its own reference
