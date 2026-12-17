#!/usr/bin/env python3
"""keyboard-layout.py — per-device keyboard layout status/selector.

Rofi selector (`menu` subcommand, with a `label` subcommand feeding the
system menu entry) for external keyboards only. The laptop built-in
keyboard always keeps the global French layout from the Sway config and is
never targeted here.

Identification model (hybrid):
- The pinned external keyboard (PINNED_ID below, kept in sync with the
  matching `input` block in dotfiles/sway/config) is the persistent target:
  Sway config gives it `ara,fr` layouts, Arabic (AZERTY) by default.
- Discovery is dynamic at every invocation: keyboards are classified from
  `swaymsg -t get_inputs`. If the pinned board is absent but another
  external keyboard is present, the menu entry reports it honestly
  ("unpinned keyboard") and the menu can apply Arabic+French to that
  board for the session via
  runtime `swaymsg input <id> xkb_layout ...` (lasts until replug/reload;
  making it permanent means updating the pinned identifier in the Sway
  config). A board already carrying Arabic layouts counts as the session
  target.
"""

import json
import os
import subprocess
import sys

PINNED_ID = "49396:432:USB_usb_keyboard"
# Laptop built-in: physically fixed French layout, excluded from discovery.
INTERNAL_ID = "1:1:AT_Translated_Set_2_keyboard"
# Sunplus mouse (Philips SPK9304) exposes keyboard-shaped interfaces for
# media keys; these are not keyboards despite their names.
KNOWN_NON_KEYBOARD_IDS = {
    "7119:2208:HID_1bcf:08a0",
    "7119:2208:HID_1bcf:08a0_Keyboard",
}
ROFI_THEME = os.path.expanduser("~/.config/sway/rofi/config.rasi")


class Keyboard:
    def __init__(
        self, identifier: str, name: str, layouts: list[str], active: str
    ) -> None:
        self.identifier = identifier
        self.name = name
        self.layouts = layouts
        self.active = active

    @property
    def has_arabic(self) -> bool:
        return any("arabic" in layout.lower() for layout in self.layouts)


def ensure_swaysock() -> None:
    if os.environ.get("SWAYSOCK"):
        return
    try:
        out = subprocess.run(
            ["systemctl", "--user", "show-environment"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        ).stdout
    except (OSError, subprocess.TimeoutExpired):
        return
    for line in out.splitlines():
        if line.startswith("SWAYSOCK="):
            os.environ["SWAYSOCK"] = line.split("=", 1)[1]
            return


def swaymsg(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["swaymsg", *args], capture_output=True, text=True, timeout=10, check=False
    )


def get_keyboards() -> list[Keyboard]:
    ensure_swaysock()
    res = swaymsg("-t", "get_inputs")
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip() or "swaymsg get_inputs failed")
    payload: object = json.loads(res.stdout)
    if not isinstance(payload, list):
        raise RuntimeError("unexpected get_inputs payload")
    keyboards: list[Keyboard] = []
    for entry in payload:
        if not isinstance(entry, dict) or entry.get("type") != "keyboard":
            continue
        identifier = entry.get("identifier")
        name = entry.get("name")
        layouts_raw = entry.get("xkb_layout_names")
        active = entry.get("xkb_active_layout_name")
        if not isinstance(identifier, str) or not isinstance(name, str):
            continue
        layouts = (
            [layout for layout in layouts_raw if isinstance(layout, str)]
            if isinstance(layouts_raw, list)
            else []
        )
        keyboards.append(
            Keyboard(
                identifier, name, layouts, active if isinstance(active, str) else ""
            )
        )
    return keyboards


def is_external_main(kb: Keyboard) -> bool:
    if kb.identifier in KNOWN_NON_KEYBOARD_IDS or kb.identifier == INTERNAL_ID:
        return False
    lowered = kb.name.lower()
    if (
        "espanso" in lowered
        or "consumer control" in lowered
        or "system control" in lowered
    ):
        return False
    if kb.identifier.startswith("0:"):  # pseudo devices: hotkeys, buttons, lid extras
        return False
    return "keyboard" in lowered


def resolve(keyboards: list[Keyboard]) -> tuple[str, Keyboard | None]:
    """Return (state, target) where state is pinned/session/unpinned/absent."""
    externals = [kb for kb in keyboards if is_external_main(kb)]
    pinned = next((kb for kb in externals if kb.identifier == PINNED_ID), None)
    if pinned is not None:
        return "pinned", pinned
    session = next((kb for kb in externals if kb.has_arabic), None)
    if session is not None:
        return "session", session
    if externals:
        return "unpinned", externals[0]
    return "absent", None


def display_name(layout: str) -> str:
    """Windows-style input-profile label: output language · keyboard layout."""
    lowered = layout.lower()
    if "azerty" in lowered and "arabic" in lowered:
        return "Arabic output · Arabic (AZERTY) layout"
    if "arabic" in lowered:
        return "Arabic output · Arabic layout"
    if "french" in lowered:
        return "Latin output · French layout"
    return f"{layout} layout"


def label() -> int:
    try:
        keyboards = get_keyboards()
    except (RuntimeError, json.JSONDecodeError):
        print("unknown")
        return 0
    state, target = resolve(keyboards)
    if state in ("pinned", "session") and target is not None:
        print(display_name(target.active) if target.active else "unknown")
    elif state == "unpinned":
        print("unpinned keyboard")
    else:
        print("not connected")
    return 0


def rofi_choose(prompt: str, entries: list[str]) -> str | None:
    res = subprocess.run(
        [
            "rofi",
            "-dmenu",
            "-i",
            "-p",
            prompt,
            "-theme",
            ROFI_THEME,
            "-theme-str",
            "listview { columns: 1; }",
        ],
        input="\n".join(entries) + "\n",
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    chosen = res.stdout.strip()
    return chosen or None


def apply_session_layouts(kb: Keyboard, variant: str) -> int:
    for args in (
        ("input", kb.identifier, "xkb_layout", "ara,fr"),
        ("input", kb.identifier, "xkb_variant", variant),
    ):
        res = swaymsg(*args)
        if res.returncode != 0:
            print(
                f"keyboard-layout: swaymsg {' '.join(args)} failed: {res.stderr.strip()}",
                file=sys.stderr,
            )
            return 1
    return 0


def menu() -> int:
    try:
        keyboards = get_keyboards()
    except (RuntimeError, json.JSONDecodeError) as exc:
        print(f"keyboard-layout: {exc}", file=sys.stderr)
        return 1
    state, target = resolve(keyboards)
    if state == "absent" or target is None:
        rofi_choose("External keyboard", ["No external keyboard connected"])
        return 0
    if state == "unpinned":
        entries = [
            "Arabic output · Arabic (AZERTY) layout — apply to this keyboard (this session)",
            "Arabic output · Arabic (basic) layout — apply to this keyboard (this session)",
        ]
        chosen = rofi_choose("External keyboard", entries)
        if chosen is None:
            return 0
        variant = "azerty," if "AZERTY" in chosen else ","
        return apply_session_layouts(target, variant)
    by_display = {display_name(layout): layout for layout in target.layouts}
    entries = [
        display + (" ●" if layout == target.active else "")
        for display, layout in by_display.items()
    ]
    chosen = rofi_choose("External keyboard", entries)
    if chosen is None:
        return 0
    wanted = by_display.get(chosen.removesuffix(" ●").strip())
    if wanted is None:
        return 0
    res = swaymsg(
        "input",
        target.identifier,
        "xkb_switch_layout",
        str(target.layouts.index(wanted)),
    )
    if res.returncode != 0:
        print(
            f"keyboard-layout: swaymsg switch failed: {res.stderr.strip()}",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in ("label", "menu"):
        print(__doc__, file=sys.stderr)
        sys.exit(2)
    sys.exit({"label": label, "menu": menu}[sys.argv[1]]())
