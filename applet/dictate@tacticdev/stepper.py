# Custom settings widget: a number stepper laid out as  [ - ] [ 10 ] [ + ]
# (GTK's own SpinButton always draws "10 - +", and its parts cannot be
# reordered with CSS.) Loaded by Cinnamon's xlet-settings via
# "type": "custom", "file": "stepper.py", "widget": "Stepper".
import gi
gi.require_version("Gtk", "3.0")
from gi.repository import Gtk, Gdk, GLib
import json
import os
import subprocess

from xapp.SettingsWidgets import SettingsWidget, SettingsLabel

# The stepper reads and writes Dictate's config.json directly (Cinnamon's JS
# settings layer can't bind "custom" keys), then restarts Dictate if running.
# The applet dir is symlinked from ~/.local/share/cinnamon/applets into the
# project's applet/ folder, so the project root is two levels above the real file.
PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
CONFIG_FILE = os.path.join(PROJECT_DIR, "config.json")


def _read_config():
    try:
        with open(CONFIG_FILE) as f:
            return json.load(f)
    except Exception:
        return {}


# Spacing fix for this settings window only. This module is loaded inside the
# Dictate settings process, so the provider never touches other apps.
_WINDOW_CSS = b"""
.primary-toolbar { padding: 14px 72px 10px 72px; }
.dictate-header { padding: 18px 80px 0 80px; }
.dictate-title { font-size: 15pt; font-weight: bold; }
.dictate-subtitle { opacity: 0.6; font-size: 9.5pt; }
.primary-toolbar stackswitcher button { padding: 4px 18px; }
stack > box > scrolledwindow > viewport > box { margin-top: 10px; margin-bottom: 24px; }
"""


def _apply_window_css():
    screen = Gdk.Screen.get_default()
    if screen is None:
        return
    provider = Gtk.CssProvider()
    provider.load_from_data(_WINDOW_CSS)
    Gtk.StyleContext.add_provider_for_screen(
        screen, provider, Gtk.STYLE_PROVIDER_PRIORITY_USER + 1)


_apply_window_css()

# Tyler's preferred size for this window (xlet-settings always opens 800x600)
WINDOW_SIZE = (686, 560)
SHOW_HINT = False   # version + hotkey hint under the "Settings" header
_sized = False


def _app_version():
    try:
        with open(os.path.join(PROJECT_DIR, "dictate.py")) as f:
            for line in f:
                if line.startswith("VERSION ="):
                    return line.split("=", 1)[1].strip().strip('"\'')
    except OSError:
        pass
    return ""


def _add_header(win):
    """Title and one-line hint above the tabs."""
    main_box = win.get_child()
    if not isinstance(main_box, Gtk.Box):
        return
    hotkey = _read_config().get("hotkey", "ctrl+space")
    pretty = " + ".join(part.capitalize() if len(part) > 2 else part.upper()
                        for part in hotkey.split("+"))
    version = _app_version()
    header = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
    header.get_style_context().add_class("dictate-header")
    title = Gtk.Label(label="Settings", xalign=0.5)
    title.get_style_context().add_class("dictate-title")
    hint = f"Hold {pretty} to dictate, double-tap to lock"
    subtitle = Gtk.Label(label=(f"v{version} · " if version else "") + hint, xalign=0.5)
    subtitle.get_style_context().add_class("dictate-subtitle")
    header.pack_start(title, False, False, 0)
    if SHOW_HINT:
        header.pack_start(subtitle, False, False, 0)
    main_box.pack_start(header, False, False, 0)
    main_box.reorder_child(header, 0)
    header.show_all()


def _size_window(widget, *_):
    global _sized
    if _sized:
        return
    win = widget.get_toplevel()
    if isinstance(win, Gtk.Window):
        _sized = True
        win.resize(*WINDOW_SIZE)
        _add_header(win)
        try:
            win.set_icon_from_file(os.path.join(PROJECT_DIR, "icons", "dictate.svg"))
        except Exception:
            pass


class Stepper(SettingsWidget):
    def __init__(self, info, key, settings):
        SettingsWidget.__init__(self)
        self.key = key
        self.mini = int(info.get("min", 0))
        self.maxi = int(info.get("max", 100))
        self.step = int(info.get("step", 1))
        self._timer = None

        label = info.get("description", key)
        if info.get("units"):
            label += " (%s)" % info["units"]
        self.label = SettingsLabel(label)
        self.pack_start(self.label, False, False, 0)

        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        box.get_style_context().add_class("linked")
        self.minus = Gtk.Button.new_from_icon_name("list-remove-symbolic", Gtk.IconSize.BUTTON)
        self.plus = Gtk.Button.new_from_icon_name("list-add-symbolic", Gtk.IconSize.BUTTON)
        self.entry = Gtk.Entry()
        self.entry.set_width_chars(4)
        self.entry.set_max_width_chars(4)
        self.entry.set_alignment(0.5)
        self.entry.set_input_purpose(Gtk.InputPurpose.DIGITS)
        box.pack_start(self.minus, False, False, 0)
        box.pack_start(self.entry, False, False, 0)
        box.pack_start(self.plus, False, False, 0)
        self.content_widget = box
        self.pack_end(box, False, False, 0)

        if info.get("tooltip"):
            self.set_tooltip_text(info["tooltip"])

        default = info.get("default", self.mini)
        self._show(_read_config().get(key, default))
        self.connect_widget_handlers()
        self.connect("realize", _size_window)

    def connect_widget_handlers(self, *args):
        self.minus.connect("clicked", lambda *_: self._nudge(-self.step))
        self.plus.connect("clicked", lambda *_: self._nudge(self.step))
        self.entry.connect("activate", lambda *_: self._commit_entry())
        self.entry.connect("focus-out-event", lambda *_: self._commit_entry() or False)

    # helpers
    def _clamp(self, v):
        return max(self.mini, min(self.maxi, int(v)))

    def _show(self, v):
        v = self._clamp(v if v is not None else self.mini)
        self.value = v
        self.entry.set_text(str(v))
        self.minus.set_sensitive(v > self.mini)
        self.plus.set_sensitive(v < self.maxi)

    def _nudge(self, delta):
        self._show(self.value + delta)
        self._apply_later()

    def _commit_entry(self):
        try:
            v = int(float(self.entry.get_text().strip()))
        except ValueError:
            v = self.value
        self._show(v)
        self._apply_later()

    def _apply_later(self):
        # batch fast clicks into one save, like the stock spin button
        if self._timer:
            GLib.source_remove(self._timer)

        def apply():
            self._timer = None
            cfg = _read_config()
            if cfg.get(self.key) != self.value:
                cfg[self.key] = self.value
                tmp = CONFIG_FILE + ".tmp"
                with open(tmp, "w") as f:
                    json.dump(cfg, f, indent=2)
                    f.write("\n")
                os.replace(tmp, CONFIG_FILE)
                subprocess.Popen(["sh", "-c", "systemctl --user is-active -q dictate.service "
                                  "&& systemctl --user restart dictate.service"])
            return False

        self._timer = GLib.timeout_add(300, apply)
