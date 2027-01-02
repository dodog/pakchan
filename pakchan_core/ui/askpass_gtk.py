#!/usr/bin/env python3
"""The password window of SUDO_ASKPASS, for when neither zenity nor kdialog is installed.

yay and paru call sudo themselves, and sudo -A asks this program for the password; it prints it
on standard output (exit 1 when cancelled). It runs as a program of its own, started by the
small `askpass` wrapper that pakchan_core.system.askpass writes: nothing here is imported by the
app, which is why this module may be imported (for tests) without opening a window.
"""

import os
import pwd
import sys
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk

# Started as a script, so pakchan_core (two folders up from here) is not on the path yet
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from pakchan_core.i18n import _

CSS = (
    b"button.pk-cancel { color: @error_color; }\n"
    b".pk-avatar { background: alpha(@window_fg_color, 0.15); border-radius: 40px; }\n"
)


def login_name() -> str:
    """The login name, like the system password dialog shows."""
    try:
        return pwd.getpwuid(os.getuid()).pw_name
    except KeyError:
        return os.environ.get("USER", "")


def user_picture():
    """The picture of the login screen: ~/.face (GNOME, Xfce), ~/.face.icon (KDE), or the one
    the accounts service keeps."""
    paths = [
        os.path.expanduser("~/.face"),
        os.path.expanduser("~/.face.icon"),
        os.path.join("/var/lib/AccountsService/icons", login_name()),
    ]
    for path in paths:
        if os.path.isfile(path):
            try:
                return Gdk.Texture.new_from_filename(path)
            except GLib.Error:  # not an image that can be read
                continue
    return None


class AskpassApp(Adw.Application):
    def __init__(self):
        super().__init__(
            application_id="com.pakchan.askpass", flags=Gio.ApplicationFlags.NON_UNIQUE
        )
        self.connect("activate", self.on_activate)
        self.cancelled = False

    def on_activate(self, app):
        css = Gtk.CssProvider()
        css.load_from_bytes(GLib.Bytes.new(CSS))
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        )

        self.win = Adw.ApplicationWindow(application=app)
        self.win.set_title(_("Authentication Required"))
        self.win.set_default_size(420, -1)
        self.win.set_resizable(False)
        self.win.connect("close-request", self.on_close_request)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        box.set_margin_top(28)
        box.set_margin_bottom(20)
        box.set_margin_start(24)
        box.set_margin_end(24)

        heading = Gtk.Label(label=_("Authentication Required"))
        heading.add_css_class("title-1")
        box.append(heading)

        message = Gtk.Label(
            label=_("Authentication is needed to change packages on this system.")
        )
        message.set_wrap(True)
        message.set_justify(Gtk.Justification.CENTER)
        message.set_max_width_chars(38)
        message.set_margin_top(4)
        box.append(message)

        picture = user_picture()
        if picture is not None:
            avatar = Adw.Avatar(size=80, text="", show_initials=False)
            avatar.set_custom_image(picture)
        else:
            # A plain grey circle with the standard person icon, like the system dialog
            avatar = Gtk.Box()
            avatar.add_css_class("pk-avatar")
            avatar.set_size_request(80, 80)
            icon = Gtk.Image.new_from_icon_name("avatar-default-symbolic")
            icon.set_pixel_size(44)
            icon.set_hexpand(True)
            icon.set_halign(Gtk.Align.CENTER)
            icon.set_valign(Gtk.Align.CENTER)
            avatar.append(icon)
        avatar.set_halign(Gtk.Align.CENTER)
        avatar.set_margin_top(14)
        box.append(avatar)

        name = Gtk.Label(label=login_name())
        name.add_css_class("heading")
        box.append(name)

        self.entry = Gtk.PasswordEntry()
        self.entry.set_property("placeholder-text", _("Password"))
        self.entry.set_show_peek_icon(True)
        self.entry.set_margin_top(6)
        self.entry.connect("activate", lambda *_a: self.submit_password())
        box.append(self.entry)

        buttons = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        buttons.set_homogeneous(True)
        buttons.set_margin_top(28)
        cancel_btn = Gtk.Button(label=_("Cancel"))
        cancel_btn.add_css_class("pill")
        cancel_btn.add_css_class("pk-cancel")
        cancel_btn.connect("clicked", lambda *_a: self.cancel())
        ok_btn = Gtk.Button(label=_("Authenticate"))
        ok_btn.add_css_class("pill")
        ok_btn.add_css_class("suggested-action")
        ok_btn.connect("clicked", lambda *_a: self.submit_password())
        buttons.append(cancel_btn)
        buttons.append(ok_btn)
        box.append(buttons)

        # No title bar: the empty parts of the window move it
        handle = Gtk.WindowHandle()
        handle.set_child(box)
        self.win.set_content(handle)
        self.win.present()
        self.entry.grab_focus()

    def on_close_request(self, *_a):
        self.cancel()
        return True

    def cancel(self):
        self.cancelled = True
        self.quit()

    def submit_password(self):
        sys.stdout.write(self.entry.get_text() + "\n")
        sys.stdout.flush()
        self.quit()


def main():
    app = AskpassApp()
    app.run(None)
    sys.exit(1 if app.cancelled else 0)


if __name__ == "__main__":
    main()
