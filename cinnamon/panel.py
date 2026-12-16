"""Add or remove AI Quota Meters without renumbering other Cinnamon applets."""

import sys

from gi.repository import Gio


def configure(settings, action, uuid):
    enabled = settings.get_strv("enabled-applets")
    # Cinnamon stores panel:zone:position:uuid:instance, sometimes with a ! before the UUID.
    entries = [entry.split(":") for entry in enabled]
    others = [":".join(e) for e in entries if len(e) < 4 or e[3].lstrip("!") != uuid]
    settings.delay()
    if action == "uninstall":
        updated = others
    elif action == "install":
        if enabled != others:
            print("AI Quota Meters is already on the panel.")
            return

        panels = settings.get_strv("panels-enabled")
        horizontal = [p.split(":")[0] for p in panels if p.endswith((":bottom", ":top"))]
        if not horizontal:
            sys.exit("AI Quota Meters needs a horizontal Cinnamon panel.")
        panel = f"panel{horizontal[0]}"
        positions = [int(e[2]) for e in entries if len(e) >= 4 and e[:2] == [panel, "right"]]
        # Cinnamon compares signed positions. Leave every existing applet in place.
        position = min(positions, default=1) - 1

        instance = settings.get_int("next-applet-id")
        updated = enabled + [f"{panel}:right:{position}:{uuid}:{instance}"]
        if not settings.set_int("next-applet-id", instance + 1):
            sys.exit("Cannot allocate a Cinnamon applet ID.")
    else:
        sys.exit("Expected install or uninstall.")

    if updated == enabled:
        return
    if not settings.set_strv("enabled-applets", updated):
        sys.exit("Cannot change Cinnamon's enabled applets.")
    settings.apply()
    Gio.Settings.sync()
    if settings.get_strv("enabled-applets") != updated:
        sys.exit("Cinnamon did not save the panel change.")
    if action == "install":
        print(f"Added AI Quota Meters to the right side of {panel}.")


if __name__ == "__main__":
    configure(Gio.Settings.new("org.cinnamon"), *sys.argv[1:])
