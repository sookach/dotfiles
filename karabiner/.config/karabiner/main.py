#!/usr/bin/env python3

import json
import copy

YABAI_BIN = "/opt/homebrew/bin/yabai"

config: dict = {
    "global": {"show_in_menu_bar": False},
    "profiles": [
        {
            "complex_modifications": {"rules": [{"manipulators": []}]},
            "devices": [
                {
                    "identifiers": {"is_keyboard": True},
                    "simple_modifications": [
                        {
                            "from": {"key_code": "caps_lock"},
                            "to": [{"key_code": "left_control"}],
                        },
                    ],
                }
            ],
            "name": "Default profile",
            "selected": True,
            "virtual_hid_keyboard": {"keyboard_type_v2": "ansi"},
        }
    ],
}


def hammerspoon_vim_mode(mode):
    return {
        "shell_command": (f"/opt/homebrew/bin/hs -c '_dotfilesSetVimMode(\"{mode}\")'")
    }


def create_manipulator(manipulator):
    manipulator["type"] = "basic"
    config["profiles"][0]["complex_modifications"]["rules"][0]["manipulators"].append(
        manipulator
    )


def create_manipulators(*manipulators):
    for manipulator in manipulators:
        create_manipulator(manipulator)


NEW_SAFARI_WINDOW = """
osascript -e '
  tell application "Safari"
    make new document at end of documents
    activate
  end tell'
'
"""

NEW_FINDER_WINDOW = """
osascript -e '
  tell application "Finder"
    make new Finder window to (get home)
    activate
  end tell
'
"""

PROGRAMS = [
    ("s", NEW_SAFARI_WINDOW),
    ("f", NEW_FINDER_WINDOW),
    ("g", "$HOME/.config/ghostty/open-window.sh"),
    ("k", "open -na Kitty --args --single-instance --directory $HOME"),
]

for c, cmd in PROGRAMS:
    create_manipulator(
        {
            "from": {"key_code": c, "modifiers": {"mandatory": ["option"]}},
            "to": [{"shell_command": cmd}],
        }
    )

create_manipulator(
    {
        "from": {"key_code": "w", "modifiers": {"mandatory": ["control", "command"]}},
        "to": [
            {"shell_command": "$HOME/.config/yabai/close-window-and-focus-sibling.sh"}
        ],
    }
)

for x, y in [("h", "west"), ("j", "south"), ("k", "north"), ("l", "east")]:
    create_manipulators(
        {
            "from": {"key_code": x, "modifiers": {"mandatory": ["control", "command"]}},
            "to": [{"shell_command": f"{YABAI_BIN} -m window --focus {y}"}],
        },
        {
            "from": {
                "key_code": x,
                "modifiers": {"mandatory": ["control", "command", "shift"]},
            },
            "to": [{"shell_command": f"{YABAI_BIN} -m window --warp {y}"}],
        },
    )


for x, y, z in [
    ("n", "stack.prev", "stack.last"),
    ("m", "stack.next", "stack.first"),
    ("s", "stack.prev", "stack.last"),
    ("d", "stack.next", "stack.first"),
]:
    create_manipulators(
        {
            "from": {"key_code": x, "modifiers": {"mandatory": ["control", "command"]}},
            "to": [
                {
                    "shell_command": f"{YABAI_BIN} -m window --focus {y} || {YABAI_BIN} -m window --focus {z}"
                }
            ],
        },
        {
            "from": {
                "key_code": x,
                "modifiers": {"mandatory": ["control", "command", "shift"]},
            },
            "to": [
                {
                    "shell_command": f"{YABAI_BIN} -m window --swap {y} --focus || {YABAI_BIN} -m window --swap {z} --focus"
                }
            ],
        },
    )


for x, y in [("y", "west"), ("u", "south"), ("i", "north"), ("o", "east")]:
    create_manipulators(
        {
            "from": {"key_code": x, "modifiers": {"mandatory": ["control", "command"]}},
            "to": [{"shell_command": f"{YABAI_BIN} -m window --stack {y}"}],
        },
        {
            "from": {
                "key_code": x,
                "modifiers": {"mandatory": ["control", "command", "shift"]},
            },
            "to": [
                {
                    "shell_command": f"{YABAI_BIN} -m window {y} --stack $({YABAI_BIN} -m query --windows --window | jq -r '.id')"
                }
            ],
        },
    )


for x, y in [
    ("h", "left:-50:0"),
    ("j", "bottom:0:50"),
    ("k", "top:0:-50"),
    ("l", "right:50:0"),
    ("y", "left:50:0"),
    ("u", "bottom:0:-50"),
    ("i", "top:0:50"),
    ("o", "right:-50:0"),
]:
    create_manipulator(
        {
            "from": {
                "key_code": x,
                "modifiers": {"mandatory": ["control", "option"]},
            },
            "to": [{"shell_command": f"{YABAI_BIN} -m window --resize {y}"}],
        }
    )

for i in range(1, 10):
    create_manipulators(
        {
            "from": {"key_code": str(i), "modifiers": {"mandatory": ["control"]}},
            "to": [{"shell_command": f"{YABAI_BIN} -m space --focus {i}"}],
        },
        {
            "from": {
                "key_code": str(i),
                "modifiers": {"mandatory": ["control", "command"]},
            },
            "to": [{"shell_command": f"{YABAI_BIN} -m window --space {i}"}],
        },
    )

for x, y in [("semicolon", "prev"), ("quote", "next"), ("p", "recent")]:
    create_manipulators(
        {
            "from": {"key_code": x, "modifiers": {"mandatory": ["control", "command"]}},
            "to": [{"shell_command": f"{YABAI_BIN} -m space --focus {y}"}],
        },
        {
            "from": {
                "key_code": x,
                "modifiers": {"mandatory": ["control", "command", "shift"]},
            },
            "to": [{"shell_command": f"{YABAI_BIN} -m window --space {y}"}],
        },
    )

for x, y in [("comma", "zoom-fullscreen"), ("period", "float"), ("slash", "split")]:
    create_manipulator(
        {
            "from": {"key_code": x, "modifiers": {"mandatory": ["control", "command"]}},
            "to": [{"shell_command": f"{YABAI_BIN} -m window --toggle {y}"}],
        }
    )


for x, y in [("b", "bsp"), ("n", "stack"), ("m", "float")]:
    create_manipulator(
        {
            "from": {
                "key_code": x,
                "modifiers": {"mandatory": ["control", "option"]},
            },
            "to": [{"shell_command": f"{YABAI_BIN} -m config layout {y}"}],
        }
    )


for x, y in [("comma", "bsp"), ("period", "stack"), ("slash", "float")]:
    create_manipulator(
        {
            "from": {
                "key_code": x,
                "modifiers": {"mandatory": ["control", "option"]},
            },
            "to": [{"shell_command": f"{YABAI_BIN} -m space --layout {y}"}],
        }
    )

create_manipulator(
    {
        "from": {
            "key_code": "b",
            "modifiers": {"mandatory": ["control", "command"]},
        },
        "to": [{"shell_command": f"{YABAI_BIN} -m window --insert stack"}],
    }
)

create_manipulators(
    {
        "from": {"key_code": "left_control", "modifiers": {"mandatory": ["fn"]}},
        "to": [{"pointing_button": "button1"}],
    },
    {
        "from": {
            "apple_vendor_top_case_key_code": "keyboard_fn",
            "modifiers": {"mandatory": ["left_control"]},
        },
        "to": [{"pointing_button": "button1"}],
    },
)

print(json.dumps(config))

