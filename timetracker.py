import gi
gi.require_version('Gtk', '4.0')
gi.require_version('Notify', '0.7')
from gi.repository import Gtk, GLib, Notify, Gdk, Pango, Gio
import argparse
import json
import os
import sys
from datetime import datetime, date
from pathlib import Path

CONFIG_DIR = Path.home() / ".config" / "timetracker"
DATA_DIR = Path.home() / ".local" / "share" / "timetracker"
CONFIG_FILE = CONFIG_DIR / "config.json"
ARCHIVE_FILE = DATA_DIR / "archive.jsonl"

DEFAULT_CONFIG = {"work_start": "09:00", "work_end": "17:30", "activities": []}

CSS = """
.activity-btn {
    padding: 8px 12px;
    border-radius: 0;
}
.activity-btn.active {
    background-color: @accent_color;
    color: @accent_fg_color;
}
.activity-btn.active label {
    color: @accent_fg_color;
}
.time-label {
    font-family: monospace;
    font-size: 0.85em;
    opacity: 0.75;
}
.activity-btn.active .time-label {
    opacity: 1;
}
.mini-activity-btn {
    padding: 3px 8px;
    border-radius: 4px;
}
.mini-activity-btn.active {
    background-color: @accent_color;
    color: @accent_fg_color;
}
.mini-activity-btn.active label {
    color: @accent_fg_color;
}
.mini-bar {
    background-color: @headerbar_bg_color;
    border-bottom: 1px solid @borders;
}
"""


def format_time(seconds):
    h = seconds // 3600
    m = (seconds % 3600) // 60
    s = seconds % 60
    return f"{h}:{m:02d}:{s:02d}"


def parse_hhmm(t):
    h, m = map(int, t.split(":"))
    return h, m


class TimeTracker(Gtk.Application):
    def __init__(self, debug=False):
        super().__init__(application_id="com.timetracker.app")
        self.activities = []
        self.active_indices = []
        self.active_start = None
        self.config = dict(DEFAULT_CONFIG)
        self.row_buttons = []
        self.row_time_labels = []
        self.archive_btn = None
        self.add_btn = None
        self.mini_activity_box = None
        self.mini_row_buttons = []
        self.main_body = None
        self._paused_by_system = None
        self._ctrl_held = False
        self._debug = debug

    def do_activate(self):
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        self._load()
        Notify.init("Time Tracker")
        self._build_window()
        self._schedule_work_events()
        GLib.timeout_add_seconds(1, self._tick)
        GLib.timeout_add_seconds(30, self._autosave)
        self._watch_system_idle()

        action = Gio.SimpleAction.new("toggle-mini", None)
        action.connect("activate", lambda *_: self._toggle_mini())
        self.add_action(action)
        self.set_accels_for_action("app.toggle-mini", ["<Control>m"])

        self.window.present()

    def _dbg(self, msg):
        if not self._debug:
            return
        print(f"{datetime.now().isoformat()} {msg}", file=sys.stderr)

    def _watch_system_idle(self):
        bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
        self._system_bus = bus  # keep a strong ref; avoid GC of the connection
        self._dbg(f"connected unique_name={bus.get_unique_name()}")

        # PrepareForSleep(before: bool) — before=True means going to sleep
        sid = bus.signal_subscribe(
            "org.freedesktop.login1",
            "org.freedesktop.login1.Manager",
            "PrepareForSleep",
            "/org/freedesktop/login1",
            None,
            Gio.DBusSignalFlags.NONE,
            self._on_prepare_for_sleep,
        )
        self._dbg(f"subscribed PrepareForSleep id={sid}")

        # Session Lock / Unlock — find our session by uid via ListSessions rather
        # than GetSessionByPID/$XDG_SESSION_ID, both of which can fail to resolve
        # depending on how the process was launched (app launcher, terminal, etc).
        session_path = None
        try:
            sessions = bus.call_sync(
                "org.freedesktop.login1",
                "/org/freedesktop/login1",
                "org.freedesktop.login1.Manager",
                "ListSessions",
                None,
                GLib.VariantType("(a(susso))"),
                Gio.DBusCallFlags.NONE,
                -1,
                None,
            ).get_child_value(0).unpack()
            uid = os.getuid()
            for _sid, session_uid, _user, _seat, path in sessions:
                if session_uid == uid:
                    session_path = path
                    break
        except GLib.Error as e:
            self._dbg(f"ListSessions failed: {e}")
            session_path = None

        self._dbg(f"session_path={session_path}")

        if session_path:
            # Some session managers (e.g. Pantheon) never call the Session's
            # Lock()/Unlock() methods, so the Lock/Unlock signals below never
            # fire — they only flip the LockedHint property. Watch both.
            for signal in ("Lock", "Unlock"):
                sid = bus.signal_subscribe(
                    "org.freedesktop.login1",
                    "org.freedesktop.login1.Session",
                    signal,
                    session_path,
                    None,
                    Gio.DBusSignalFlags.NONE,
                    self._on_session_lock if signal == "Lock" else self._on_session_unlock,
                )
                self._dbg(f"subscribed {signal} id={sid} path={session_path}")
            sid = bus.signal_subscribe(
                "org.freedesktop.login1",
                "org.freedesktop.DBus.Properties",
                "PropertiesChanged",
                session_path,
                "org.freedesktop.login1.Session",
                Gio.DBusSignalFlags.NONE,
                self._on_session_properties_changed,
            )
            self._dbg(f"subscribed PropertiesChanged id={sid} path={session_path}")

    def _on_prepare_for_sleep(self, _conn, _sender, _path, _iface, _signal, params, *_):
        self._dbg(f"PrepareForSleep fired: {params.print_(True)}")
        going_to_sleep = params.get_child_value(0).get_boolean()
        if going_to_sleep:
            self._auto_pause()
        else:
            self._auto_resume()

    def _on_session_lock(self, *_):
        self._dbg("Lock signal fired")
        self._auto_pause()

    def _on_session_unlock(self, *_):
        self._dbg("Unlock signal fired")
        self._auto_resume()

    def _on_session_properties_changed(self, _conn, _sender, _path, _iface, _signal, params, *_):
        changed = params.get_child_value(1).unpack()
        self._dbg(f"PropertiesChanged fired: {changed}")
        if "LockedHint" not in changed:
            return
        if changed["LockedHint"]:
            self._auto_pause()
        else:
            self._auto_resume()

    def _auto_pause(self):
        self._dbg(f"_auto_pause active_indices={self.active_indices} already_paused={self._paused_by_system is not None}")
        if self._paused_by_system is not None:
            return  # already paused by an earlier signal in this lock event — a
            # duplicate/late Lock or LockedHint delivery must not clobber the
            # saved indices before _auto_resume gets to use them.
        if self.active_indices:
            self._paused_by_system = list(self.active_indices)
            self._pause_all()
            self._update_styles()
            self._save()

    def _auto_resume(self):
        indices = getattr(self, "_paused_by_system", None)
        self._dbg(f"_auto_resume indices={indices}")
        if indices and all(i < len(self.activities) for i in indices):
            self._start(indices)
            self._update_styles()
            self._save()
            names = ", ".join(f'"{self.activities[i]["name"]}"' for i in indices)
            Notify.Notification.new("Time Tracker", f'Resumed tracking {names}').show()
        self._paused_by_system = None

    def _load(self):
        if CONFIG_FILE.exists():
            data = json.loads(CONFIG_FILE.read_text())
            self.config.update({k: v for k, v in data.items() if k != "activities"})
            self.activities = data.get("activities", [])
        for a in self.activities:
            a.setdefault("seconds", 0)
        self.config["mini_mode"] = False  # always start in normal mode

    def _save(self):
        self.config["activities"] = self.activities
        CONFIG_FILE.write_text(json.dumps(self.config, indent=2))

    def _build_window(self):
        self.window = Gtk.ApplicationWindow(application=self)
        self.window.set_title("Time Tracker")
        self.window.set_default_size(240, -1)
        self.window.set_resizable(False)

        key_controller = Gtk.EventControllerKey()
        key_controller.connect("key-pressed", self._on_key_pressed)
        key_controller.connect("key-released", self._on_key_released)
        self.window.add_controller(key_controller)

        # Normal header bar
        header = Gtk.HeaderBar()
        header.set_show_title_buttons(False)
        gear = Gtk.Button(icon_name="preferences-system-symbolic")
        gear.add_css_class("flat")
        gear.connect("clicked", self._show_prefs)
        header.pack_start(gear)
        self.archive_btn = Gtk.Button(label="Archive")
        self.archive_btn.add_css_class("suggested-action")
        self.archive_btn.connect("clicked", self._do_archive)
        header.pack_end(self.archive_btn)
        self.window.set_titlebar(header)

        # Mini bar — a draggable horizontal strip replacing the whole window in mini mode
        mini_inner = Gtk.Box(spacing=4)
        mini_inner.add_css_class("mini-bar")
        mini_inner.set_margin_start(4)
        mini_inner.set_margin_end(4)
        mini_inner.set_margin_top(4)
        mini_inner.set_margin_bottom(4)

        mini_gear = Gtk.Button(icon_name="preferences-system-symbolic")
        mini_gear.add_css_class("flat")
        mini_gear.connect("clicked", self._show_prefs)
        mini_inner.append(mini_gear)

        sep = Gtk.Separator(orientation=Gtk.Orientation.VERTICAL)
        sep.set_margin_start(2)
        sep.set_margin_end(2)
        mini_inner.append(sep)

        self.mini_activity_box = Gtk.Box(spacing=2)
        mini_inner.append(self.mini_activity_box)

        filler = Gtk.Box()
        filler.set_hexpand(True)
        mini_inner.append(filler)

        close_btn = Gtk.Button(icon_name="window-close-symbolic")
        close_btn.add_css_class("flat")
        close_btn.connect("clicked", lambda _: self._toggle_mini())
        mini_inner.append(close_btn)

        self.mini_bar = Gtk.WindowHandle()
        self.mini_bar.set_child(mini_inner)
        self.mini_bar.set_visible(False)

        # Main body
        self.main_body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.list_box = Gtk.ListBox()
        self.list_box.set_selection_mode(Gtk.SelectionMode.NONE)
        self.list_box.add_css_class("boxed-list")
        self.main_body.append(self.list_box)
        self.add_btn = Gtk.Button(label="+ Add activity")
        self.add_btn.add_css_class("flat")
        self.add_btn.set_margin_top(4)
        self.add_btn.set_margin_bottom(4)
        self.add_btn.connect("clicked", self._add_activity)
        self.main_body.append(self.add_btn)

        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        outer.append(self.mini_bar)
        outer.append(self.main_body)
        self.window.set_child(outer)

        provider = Gtk.CssProvider()
        provider.load_from_string(CSS)
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        )

        self._rebuild_list()
        self._apply_mini_mode()

    def _toggle_mini(self):
        self.config["mini_mode"] = not self.config.get("mini_mode", False)
        self._save()
        self._rebuild_list()
        self._apply_mini_mode()

    def _apply_mini_mode(self):
        mini = self.config.get("mini_mode", False)
        self.window.set_decorated(not mini)
        self.mini_bar.set_visible(mini)
        self.main_body.set_visible(not mini)
        if not mini:
            self.window.set_default_size(240, -1)
            self.window.set_size_request(240, -1)
        else:
            self.window.set_size_request(-1, -1)

    def _rebuild_list(self):
        while (c := self.list_box.get_first_child()):
            self.list_box.remove(c)
        self.row_buttons = []
        self.row_time_labels = []
        for i, a in enumerate(self.activities):
            self.list_box.append(self._make_row(i, a))
        self._rebuild_mini_bar()

    def _rebuild_mini_bar(self):
        while (c := self.mini_activity_box.get_first_child()):
            self.mini_activity_box.remove(c)
        self.mini_row_buttons = []
        for i, a in enumerate(self.activities):
            btn = Gtk.Button(label=a["name"])
            btn.add_css_class("flat")
            btn.add_css_class("mini-activity-btn")
            if i in self.active_indices:
                btn.add_css_class("active")
            btn.connect("clicked", self._on_click, i)

            self.mini_activity_box.append(btn)
            self.mini_row_buttons.append(btn)

    def _make_row(self, index, activity):
        row = Gtk.ListBoxRow()
        row.set_activatable(False)

        btn = Gtk.Button()
        btn.add_css_class("flat")
        btn.add_css_class("activity-btn")

        box = Gtk.Box(spacing=8)
        name = Gtk.Label(label=activity["name"])
        name.set_halign(Gtk.Align.START)
        name.set_hexpand(True)
        name.set_ellipsize(Pango.EllipsizeMode.END)

        tl = Gtk.Label(label=format_time(activity["seconds"]))
        tl.add_css_class("time-label")
        tl.set_halign(Gtk.Align.END)

        box.append(name)
        box.append(tl)
        btn.set_child(box)
        btn.connect("clicked", self._on_click, index)

        right_click = Gtk.GestureClick()
        right_click.set_button(3)
        right_click.connect("pressed", self._on_right_click, index)
        btn.add_controller(right_click)

        if index in self.active_indices:
            btn.add_css_class("active")

        row.set_child(btn)
        self.row_buttons.append(btn)
        self.row_time_labels.append(tl)
        return row

    def _on_key_pressed(self, controller, keyval, keycode, state):
        if keyval in (Gdk.KEY_Control_L, Gdk.KEY_Control_R):
            self._ctrl_held = True
        return False

    def _on_key_released(self, controller, keyval, keycode, state):
        if keyval in (Gdk.KEY_Control_L, Gdk.KEY_Control_R):
            self._ctrl_held = False
        return False

    def _on_click(self, btn, index):
        if self._ctrl_held:
            self._on_ctrl_click(index)
            return
        if index in self.active_indices:
            self._pause_all()
        else:
            if self.active_indices:
                self._pause_all()
            self._start([index])
        self._update_styles()
        self._save()

    def _on_ctrl_click(self, index):
        if not self.active_indices:
            self._start([index])
        elif index not in self.active_indices:
            self._commit_active(rebase=True)
            self.active_indices.append(index)
        self._update_styles()
        self._save()

    def _start(self, indices):
        self.active_indices = list(indices)
        self.active_start = datetime.now()

    def _commit_active(self, rebase):
        if self.active_start is not None and self.active_indices:
            elapsed = (datetime.now() - self.active_start).total_seconds() / len(self.active_indices)
            for i in self.active_indices:
                self.activities[i]["seconds"] += int(elapsed)
                if i < len(self.row_time_labels):
                    self.row_time_labels[i].set_text(format_time(self.activities[i]["seconds"]))
        if rebase:
            self.active_start = datetime.now()
        else:
            self.active_indices = []
            self.active_start = None

    def _pause_all(self):
        self._commit_active(rebase=False)

    def _autosave(self):
        if self.active_indices:
            self._commit_active(rebase=True)
        self._save()
        return True

    def _update_styles(self):
        for i, btn in enumerate(self.row_buttons):
            if i in self.active_indices:
                btn.add_css_class("active")
            else:
                btn.remove_css_class("active")
        for i, btn in enumerate(self.mini_row_buttons):
            if i in self.active_indices:
                btn.add_css_class("active")
            else:
                btn.remove_css_class("active")

    def _tick(self):
        if self.active_indices and self.active_start is not None:
            elapsed = (datetime.now() - self.active_start).total_seconds() / len(self.active_indices)
            for i in self.active_indices:
                if i < len(self.row_time_labels):
                    total = self.activities[i]["seconds"] + int(elapsed)
                    self.row_time_labels[i].set_text(format_time(total))
        return True

    def _add_activity(self, *_):
        win = Gtk.Window(title="Add Activity", transient_for=self.window, modal=True)
        win.set_default_size(200, -1)
        win.set_resizable(False)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        box.set_margin_top(12)
        box.set_margin_bottom(12)
        box.set_margin_start(12)
        box.set_margin_end(12)

        entry = Gtk.Entry(placeholder_text="Activity name")
        box.append(entry)

        btn_row = Gtk.Box(spacing=8, halign=Gtk.Align.END)
        cancel_btn = Gtk.Button(label="Cancel")
        add_btn = Gtk.Button(label="Add")
        add_btn.add_css_class("suggested-action")
        btn_row.append(cancel_btn)
        btn_row.append(add_btn)
        box.append(btn_row)

        win.set_child(box)

        def do_add():
            name = entry.get_text().strip()
            if name:
                self.activities.append({"name": name, "seconds": 0})
                self._rebuild_list()
                self._save()
            win.destroy()

        add_btn.connect("clicked", lambda _: do_add())
        cancel_btn.connect("clicked", lambda _: win.destroy())
        entry.connect("activate", lambda _: do_add())
        win.present()

    def _on_right_click(self, gesture, n, x, y, index):
        widget = gesture.get_widget()
        popover = Gtk.Popover()
        popover.set_parent(widget)
        rect = Gdk.Rectangle()
        rect.x, rect.y, rect.width, rect.height = int(x), int(y), 1, 1
        popover.set_pointing_to(rect)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        box.set_margin_top(4)
        box.set_margin_bottom(4)
        box.set_margin_start(4)
        box.set_margin_end(4)

        edit_btn = Gtk.Button(label="Edit time")
        edit_btn.add_css_class("flat")
        remove_btn = Gtk.Button(label="Remove")
        remove_btn.add_css_class("flat")
        remove_btn.add_css_class("destructive-action")
        box.append(edit_btn)
        box.append(remove_btn)
        popover.set_child(box)

        def on_edit(_):
            popover.popdown()
            self._edit_time(widget, index)

        def on_remove(_):
            popover.popdown()
            name = self.activities[index]["name"]
            dlg = Gtk.AlertDialog()
            dlg.set_message(f'Remove "{name}"?')
            dlg.set_buttons(["Cancel", "Remove"])
            dlg.set_cancel_button(0)
            dlg.set_default_button(1)

            def on_done(d, result):
                try:
                    if d.choose_finish(result) == 1:
                        if index in self.active_indices:
                            self.active_indices.remove(index)
                            if not self.active_indices:
                                self.active_start = None
                        self.active_indices = [i - 1 if i > index else i for i in self.active_indices]
                        del self.activities[index]
                        self._rebuild_list()
                        self._save()
                except GLib.Error:
                    pass

            dlg.choose(self.window, None, on_done)

        edit_btn.connect("clicked", on_edit)
        remove_btn.connect("clicked", on_remove)
        popover.popup()

    def _edit_time(self, parent_widget, index):
        activity = self.activities[index]
        if index in self.active_indices and self.active_start is not None:
            elapsed = (datetime.now() - self.active_start).total_seconds() / len(self.active_indices)
            current = activity["seconds"] + int(elapsed)
        else:
            current = activity["seconds"]

        popover = Gtk.Popover()
        popover.set_parent(parent_widget)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        box.set_margin_top(12)
        box.set_margin_bottom(12)
        box.set_margin_start(12)
        box.set_margin_end(12)

        h, m, s = current // 3600, (current % 3600) // 60, current % 60
        entry = Gtk.Entry(text=f"{h}:{m:02d}:{s:02d}")
        entry.set_placeholder_text("H:MM:SS")
        box.append(entry)

        btn_row = Gtk.Box(spacing=8, halign=Gtk.Align.END)
        cancel_btn = Gtk.Button(label="Cancel")
        save_btn = Gtk.Button(label="Save")
        save_btn.add_css_class("suggested-action")
        btn_row.append(cancel_btn)
        btn_row.append(save_btn)
        box.append(btn_row)

        popover.set_child(box)

        def do_save():
            parts = entry.get_text().strip().split(":")
            try:
                if len(parts) == 2:
                    new_secs = int(parts[0]) * 3600 + int(parts[1]) * 60
                elif len(parts) == 3:
                    new_secs = int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
                else:
                    return
            except ValueError:
                return
            new_secs = max(0, new_secs)
            if index in self.active_indices:
                self._commit_active(rebase=True)
                self.activities[index]["seconds"] = new_secs
            else:
                self.activities[index]["seconds"] = new_secs
            self._rebuild_list()
            self._save()
            popover.popdown()

        save_btn.connect("clicked", lambda _: do_save())
        cancel_btn.connect("clicked", lambda _: popover.popdown())
        entry.connect("activate", lambda _: do_save())
        popover.popup()

    def _do_archive(self, *_):
        if self.active_indices:
            self._pause_all()
            self._update_styles()

        entry = {
            "date": date.today().isoformat(),
            "archived_at": datetime.now().isoformat(timespec="seconds"),
            "activities": [{"name": a["name"], "seconds": a["seconds"]} for a in self.activities],
        }
        with open(ARCHIVE_FILE, "a") as f:
            f.write(json.dumps(entry) + "\n")

        for a in self.activities:
            a["seconds"] = 0
        self._rebuild_list()
        self._save()
        Gio.AppInfo.launch_default_for_uri(DATA_DIR.as_uri(), None)

    def _show_prefs(self, btn, *_):
        popover = Gtk.Popover()
        popover.set_parent(btn)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        box.set_margin_top(12)
        box.set_margin_bottom(12)
        box.set_margin_start(12)
        box.set_margin_end(12)

        def labeled_entry(label_text, value):
            row = Gtk.Box(spacing=8)
            row.append(Gtk.Label(label=label_text))
            e = Gtk.Entry(text=value)
            e.set_hexpand(True)
            row.append(e)
            box.append(row)
            return e

        start_e = labeled_entry("Start:", self.config.get("work_start", "09:00"))
        end_e = labeled_entry("End:", self.config.get("work_end", "17:30"))

        mini_row = Gtk.Box(spacing=8)
        mini_row.append(Gtk.Label(label="Mini mode:"))
        mini_switch = Gtk.Switch()
        mini_switch.set_active(self.config.get("mini_mode", False))
        mini_switch.set_halign(Gtk.Align.END)
        mini_switch.set_hexpand(True)
        mini_row.append(mini_switch)
        box.append(mini_row)

        btn_row = Gtk.Box(spacing=8, halign=Gtk.Align.END)
        cancel_btn = Gtk.Button(label="Cancel")
        save_btn = Gtk.Button(label="Save")
        save_btn.add_css_class("suggested-action")
        btn_row.append(cancel_btn)
        btn_row.append(save_btn)
        box.append(btn_row)

        popover.set_child(box)

        def do_save():
            self.config["work_start"] = start_e.get_text().strip()
            self.config["work_end"] = end_e.get_text().strip()
            self.config["mini_mode"] = mini_switch.get_active()
            self._save()
            self._schedule_work_events()
            self._rebuild_list()
            self._apply_mini_mode()
            popover.popdown()

        save_btn.connect("clicked", lambda _: do_save())
        cancel_btn.connect("clicked", lambda _: popover.popdown())
        popover.popup()

    def _schedule_work_events(self):
        now = datetime.now()
        today = now.date()

        def to_dt(hhmm):
            h, m = parse_hhmm(hhmm)
            return datetime(today.year, today.month, today.day, h, m)

        try:
            start_dt = to_dt(self.config.get("work_start", "09:00"))
            end_dt = to_dt(self.config.get("work_end", "17:30"))
        except ValueError:
            return

        secs_to_start = (start_dt - now).total_seconds()
        if secs_to_start > 0:
            GLib.timeout_add_seconds(int(secs_to_start), self._notify_start)

        secs_to_end = (end_dt - now).total_seconds()
        if secs_to_end > 0:
            GLib.timeout_add_seconds(int(secs_to_end), self._auto_archive)

    def _notify_start(self):
        Notify.Notification.new("Time Tracker", "Your working day has started. Start tracking!").show()
        return False

    def _auto_archive(self):
        self._do_archive()
        Notify.Notification.new("Time Tracker", "Working day ended. Time archived.").show()
        return False


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--debug", action="store_true", help="log system D-Bus signal activity to stderr")
    args = parser.parse_args()
    app = TimeTracker(debug=args.debug)
    app.run([])
