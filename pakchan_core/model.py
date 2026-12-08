"""The Package class: one package from any source."""

from dataclasses import dataclass


@dataclass
class Package:
    name: str
    version: str
    new_version: str
    description: str
    repo: str  # "pacman"|"aur"|"flatpak"|"snap"
    installed_size: str = ""
    license: str = ""
    url: str = ""
    depends: str = ""
    checked: bool = False
    marked_remove: bool = False  # True = this checkbox means "uninstall", not "install/update"
    is_dep: bool = False
    has_desktop_entry: bool = False  # True if a .desktop launcher exists
    icon_name: str = ""  # icon theme name to look up for this package's row
    size_bytes: int = 0  # raw installed size, used for sorting (installed_size is display-only)
    changelog: dict | None = None
    installed: bool = True  # False = search result not yet installed
    remote: str = (
        ""  # flatpak: remote to install from (e.g. "flathub"), for not-yet-installed search results
    )
    installation: str = ""  # flatpak: "system" or "user", where an installed app lives
    enrich_tried: bool = False  # the missing details were looked up once (enrich_pkg)
    display_name: str = (
        ""  # nice name (e.g. "Text Editor") — falls back to `name` (the technical id) when empty
    )

    @property
    def has_update(self) -> bool:
        if not self.new_version:
            return False
        # rebuilt Flatpak without a new version number
        return self.new_version != self.version or self.repo == "flatpak"

    @property
    def update_label(self) -> str:
        """show after the arrow: a rebuilt Flatpak keeps its version number."""
        return "new build" if self.new_version == self.version else self.new_version

    @property
    def cl_key(self) -> str:
        """Unique cache key — fix #11."""
        return f"{self.repo}:{self.name}"
