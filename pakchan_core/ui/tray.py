"""Autostart and the tray icon (StatusNotifier and DBusMenu over D-Bus)."""

import logging
import os
import time
from pathlib import Path
from typing import ClassVar

from gi.repository import Gio, GLib

from ..util import dbg

log = logging.getLogger("pakchan.tray")

APP_ID = "sk.mayday.pakchan"


def autostart_file() -> Path:
    return (
        Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
        / "autostart"
        / f"{APP_ID}.desktop"
    )


def set_autostart(enabled: bool) -> bool:
    """Create or remove the start-at-login entry; False if that was not possible."""
    path = autostart_file()
    try:
        if not enabled:
            path.unlink(missing_ok=True)
            return True
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "[Desktop Entry]\nType=Application\nName=Pakchan\n"
            "Comment=Package manager with real changelogs\n"
            "Exec=pakchan --background\n"
            f"Icon={APP_ID}\nTerminal=false\nX-GNOME-Autostart-enabled=true\n",
            encoding="utf-8",
        )
        return True
    except OSError as e:
        dbg(f"[autostart] {e}")
        return False


def tray_host_available() -> bool:
    """Tray icon host (GNOME AppIndicator, KDE)"""
    try:
        conn = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        reply = conn.call_sync(
            "org.freedesktop.DBus",
            "/org/freedesktop/DBus",
            "org.freedesktop.DBus",
            "NameHasOwner",
            GLib.Variant("(s)", ("org.kde.StatusNotifierWatcher",)),
            GLib.VariantType("(b)"),
            Gio.DBusCallFlags.NONE,
            1000,
            None,
        )
        return bool(reply.unpack()[0])
    except GLib.Error:
        return False


_SNI_XML = """<node><interface name="org.kde.StatusNotifierItem">
  <property name="Category" type="s" access="read"/>
  <property name="Id" type="s" access="read"/>
  <property name="Title" type="s" access="read"/>
  <property name="Status" type="s" access="read"/>
  <property name="WindowId" type="u" access="read"/>
  <property name="IconName" type="s" access="read"/>
  <property name="IconPixmap" type="a(iiay)" access="read"/>
  <property name="OverlayIconName" type="s" access="read"/>
  <property name="OverlayIconPixmap" type="a(iiay)" access="read"/>
  <property name="AttentionIconName" type="s" access="read"/>
  <property name="AttentionIconPixmap" type="a(iiay)" access="read"/>
  <property name="AttentionMovieName" type="s" access="read"/>
  <property name="ToolTip" type="(sa(iiay)ss)" access="read"/>
  <property name="ItemIsMenu" type="b" access="read"/>
  <property name="Menu" type="o" access="read"/>
  <method name="ContextMenu"><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
  <method name="Activate"><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
  <method name="SecondaryActivate"><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
  <method name="Scroll"><arg type="i" direction="in"/><arg type="s" direction="in"/></method>
  <method name="ProvideXdgActivationToken"><arg type="s" direction="in"/></method>
  <signal name="NewTitle"/><signal name="NewIcon"/><signal name="NewAttentionIcon"/>
  <signal name="NewOverlayIcon"/><signal name="NewToolTip"/>
  <signal name="NewStatus"><arg type="s"/></signal>
</interface></node>"""


_DBUSMENU_XML = """<node><interface name="com.canonical.dbusmenu">
  <property name="Version" type="u" access="read"/>
  <property name="TextDirection" type="s" access="read"/>
  <property name="Status" type="s" access="read"/>
  <property name="IconThemePath" type="as" access="read"/>
  <method name="GetLayout">
    <arg type="i" name="parentId" direction="in"/><arg type="i" name="recursionDepth" direction="in"/>
    <arg type="as" name="propertyNames" direction="in"/>
    <arg type="u" name="revision" direction="out"/><arg type="(ia{sv}av)" name="layout" direction="out"/>
  </method>
  <method name="GetGroupProperties">
    <arg type="ai" name="ids" direction="in"/><arg type="as" name="propertyNames" direction="in"/>
    <arg type="a(ia{sv})" name="properties" direction="out"/>
  </method>
  <method name="GetProperty">
    <arg type="i" name="id" direction="in"/><arg type="s" name="name" direction="in"/>
    <arg type="v" name="value" direction="out"/>
  </method>
  <method name="Event">
    <arg type="i" name="id" direction="in"/><arg type="s" name="eventId" direction="in"/>
    <arg type="v" name="data" direction="in"/><arg type="u" name="timestamp" direction="in"/>
  </method>
  <method name="EventGroup">
    <arg type="a(isvu)" name="events" direction="in"/><arg type="ai" name="idErrors" direction="out"/>
  </method>
  <method name="AboutToShow">
    <arg type="i" name="id" direction="in"/><arg type="b" name="needUpdate" direction="out"/>
  </method>
  <method name="AboutToShowGroup">
    <arg type="ai" name="ids" direction="in"/>
    <arg type="ai" name="updatesNeeded" direction="out"/><arg type="ai" name="idErrors" direction="out"/>
  </method>
  <signal name="ItemsPropertiesUpdated">
    <arg type="a(ia{sv})" name="updatedProps"/><arg type="a(ias)" name="removedProps"/>
  </signal>
  <signal name="LayoutUpdated"><arg type="u" name="revision"/><arg type="i" name="parent"/></signal>
  <signal name="ItemActivationRequested"><arg type="i" name="id"/><arg type="u" name="timestamp"/></signal>
</interface></node>"""


def _register_dbus_object(conn, path: str, info, on_call, on_get_property) -> int:
    """Export an object on the bus."""
    new = getattr(conn, "register_object_with_closures2", None)
    if new is not None:
        try:
            return new(path, info, on_call, on_get_property, None)
        except TypeError as e:  # a PyGObject that cannot wrap the callables
            dbg(f"[tray] register_object_with_closures2 failed ({e}), using register_object")
    return conn.register_object(path, info, on_call, on_get_property, None)


def activate_with_token(app, token: str, on_fail):
    """Take focus on tray open"""
    conn, path = app.get_dbus_connection(), app.get_dbus_object_path()
    if not (token and conn and path):
        on_fail()
        return
    platform = {
        "activation-token": GLib.Variant("s", token),
        "desktop-startup-id": GLib.Variant("s", token),
    }

    def done(c, result):
        try:
            c.call_finish(result)
        except GLib.Error as e:
            dbg(f"[tray] activation with a token failed: {e}")
            on_fail()

    conn.call(
        app.get_application_id(),
        path,
        "org.freedesktop.Application",
        "Activate",
        GLib.Variant("(a{sv})", (platform,)),
        None,
        Gio.DBusCallFlags.NONE,
        5000,
        None,
        done,
    )


class TrayIcon:
    """Tray icon over the StatusNotifierItem protocol, with a small dbusmenu menu."""

    ITEM_PATH, MENU_PATH = "/StatusNotifierItem", "/MenuBar"
    WATCHER = "org.kde.StatusNotifierWatcher"
    ENTRIES = (
        (1, "Open Pakchan", "open"),
        (2, "Check for updates", "updates"),
        (3, None, None),
        (4, "Quit", "quit"),
    )  # id, label, action (None = separator)
    _ITEM_PROPS: ClassVar = {
        "Category": ("s", "ApplicationStatus"),
        "Id": ("s", APP_ID),
        "Title": ("s", "Pakchan"),
        "Status": ("s", "Active"),
        "WindowId": ("u", 0),
        "IconName": ("s", APP_ID),
        "IconPixmap": ("a(iiay)", []),
        "OverlayIconName": ("s", ""),
        "OverlayIconPixmap": ("a(iiay)", []),
        "AttentionIconName": ("s", ""),
        "AttentionIconPixmap": ("a(iiay)", []),
        "AttentionMovieName": ("s", ""),
        "ToolTip": ("(sa(iiay)ss)", (APP_ID, [], "Pakchan", "")),
        "ItemIsMenu": ("b", False),
        "Menu": ("o", MENU_PATH),
    }
    _MENU_PROPS: ClassVar = {
        "Version": ("u", 3),
        "TextDirection": ("s", "ltr"),
        "Status": ("s", "normal"),
        "IconThemePath": ("as", []),
    }

    def __init__(self, on_action, on_host):
        self._on_action, self._on_host = on_action, on_host
        self._conn, self._ids, self._owner, self._watch = None, [], 0, 0
        self._acquired = self._host = self.registered = False
        self._token = ("", 0.0)  # (xdg-activation token, when it arrived)
        self._name = f"org.kde.StatusNotifierItem-{os.getpid()}-1"

    def take_token(self) -> str:
        """The focus permission the tray host handed over before the click"""
        token, arrived = self._token
        self._token = ("", 0.0)
        return token if token and time.monotonic() - arrived < 10 else ""

    # -- life cycle --
    def start(self) -> bool:
        try:
            self._conn = Gio.bus_get_sync(Gio.BusType.SESSION, None)
            item = Gio.DBusNodeInfo.new_for_xml(_SNI_XML).interfaces[0]
            menu = Gio.DBusNodeInfo.new_for_xml(_DBUSMENU_XML).interfaces[0]
            self._ids = [
                _register_dbus_object(
                    self._conn, self.ITEM_PATH, item, self._item_call, self._item_get
                ),
                _register_dbus_object(
                    self._conn, self.MENU_PATH, menu, self._menu_call, self._menu_get
                ),
            ]
            self._owner = Gio.bus_own_name_on_connection(
                self._conn, self._name, Gio.BusNameOwnerFlags.NONE, self._name_acquired, None
            )
            self._watch = Gio.bus_watch_name_on_connection(
                self._conn,
                self.WATCHER,
                Gio.BusNameWatcherFlags.NONE,
                self._appeared,
                self._vanished,
            )
            return True
        except GLib.Error as e:
            dbg(f"[tray] could not start: {e}")
            self.stop()
            return False

    def stop(self):
        conn, self._conn = self._conn, None
        if conn is not None:
            for obj_id in self._ids:
                conn.unregister_object(obj_id)
        if self._owner:
            Gio.bus_unown_name(self._owner)
        if self._watch:
            Gio.bus_unwatch_name(self._watch)
        self._ids, self._owner, self._watch = [], 0, 0
        self._acquired = self._host = self.registered = False

    def _name_acquired(self, _conn, _name):
        self._acquired = True
        self._register()

    def _appeared(self, _conn, _name, _owner):
        self._host = True
        self._register()

    def _vanished(self, _conn, _name):
        self._host = False
        if self.registered:
            log.info("the tray host disappeared")
            self.registered = False
            self._on_host(False)

    def _register(self):
        if self._conn is None or not (self._acquired and self._host) or self.registered:
            return
        self._conn.call(
            self.WATCHER,
            "/StatusNotifierWatcher",
            self.WATCHER,
            "RegisterStatusNotifierItem",
            GLib.Variant("(s)", (self._name,)),
            None,
            Gio.DBusCallFlags.NONE,
            5000,
            None,
            self._register_done,
        )

    def _register_done(self, conn, result):
        try:
            conn.call_finish(result)
        except GLib.Error as e:
            dbg(f"[tray] registering failed: {e}")
            return
        if self._conn is not None and self._host and not self.registered:
            self.registered = True
            self._on_host(True)

    # -- org.kde.StatusNotifierItem --
    def _item_get(self, _conn, _sender, _path, _iface, prop):
        kind, value = self._ITEM_PROPS[prop]
        return GLib.Variant(kind, value)

    def _item_call(self, _conn, _sender, _path, _iface, method, params, invocation):
        if method == "ProvideXdgActivationToken":
            self._token = (params.unpack()[0], time.monotonic())
        elif method in ("Activate", "SecondaryActivate"):
            self._on_action("open")
        invocation.return_value(None)  # ContextMenu and Scroll: the host shows the menu itself

    # -- com.canonical.dbusmenu --
    def _menu_get(self, _conn, _sender, _path, _iface, prop):
        kind, value = self._MENU_PROPS[prop]
        return GLib.Variant(kind, value)

    def _props(self, entry_id: int) -> dict:
        label = next((e[1] for e in self.ENTRIES if e[0] == entry_id), None)
        if entry_id == 0:
            return {"children-display": GLib.Variant("s", "submenu")}
        if label is None:
            return {"type": GLib.Variant("s", "separator")}
        return {
            "label": GLib.Variant("s", label),
            "enabled": GLib.Variant("b", True),
            "visible": GLib.Variant("b", True),
        }

    def _layout(self):
        children = [GLib.Variant("(ia{sv}av)", (e[0], self._props(e[0]), [])) for e in self.ENTRIES]
        return (0, self._props(0), children)

    def _clicked(self, entry_id: int, event: str):
        action = next((e[2] for e in self.ENTRIES if e[0] == entry_id), None)
        if event == "clicked" and action:
            self._on_action(action)

    def _menu_call(self, _conn, _sender, _path, _iface, method, params, invocation):
        try:
            args = params.unpack()
            if method == "GetLayout":
                reply = GLib.Variant("(u(ia{sv}av))", (1, self._layout()))
            elif method == "GetGroupProperties":
                ids = args[0] or [e[0] for e in self.ENTRIES]
                reply = GLib.Variant("(a(ia{sv}))", ([(i, self._props(i)) for i in ids],))
            elif method == "GetProperty":
                reply = GLib.Variant(
                    "(v)", (self._props(args[0]).get(args[1], GLib.Variant("s", "")),)
                )
            elif method == "Event":
                self._clicked(args[0], args[1])
                reply = None
            elif method == "EventGroup":
                for entry_id, event, _data, _stamp in args[0]:
                    self._clicked(entry_id, event)
                reply = GLib.Variant("(ai)", ([],))
            elif method == "AboutToShow":
                reply = GLib.Variant("(b)", (False,))
            elif method == "AboutToShowGroup":
                reply = GLib.Variant("(aiai)", ([], []))
            else:
                invocation.return_dbus_error("org.freedesktop.DBus.Error.UnknownMethod", method)
                return
            invocation.return_value(reply)
        except Exception as e:  # D-Bus callback: the caller always gets an error reply
            log.exception("%s failed", method)
            dbg(f"[tray] {method}: {e}")
            invocation.return_dbus_error("org.freedesktop.DBus.Error.Failed", str(e))
