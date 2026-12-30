"""Application control: launch, activate, enumerate."""
from __future__ import annotations

import os
import subprocess

try:
    from AppKit import NSWorkspace
    _OK = True
except Exception:  # pragma: no cover
    _OK = False


def open_app(name: str, *, activate: bool = True) -> str:
    """Launch or focus an app by name (e.g. 'Safari', 'Notes'). ``activate=False``: launch it
    behind the app that is in front."""
    try:
        subprocess.run(["open", *([] if activate else ["-g"]), "-a", name], check=True,
                       capture_output=True, text=True, timeout=15)
        return f"Opened {name}" + ("" if activate else " in the background")
    except subprocess.CalledProcessError as e:
        return f"Failed to open {name}: {e.stderr.strip() or e}"
    except Exception as e:  # noqa: BLE001
        return f"Failed to open {name}: {e}"


def bundle_id(name: str) -> str:
    """The bundle id of an installed app, by name or path. '' when it is not known. An app can
    run under another name than that of its file ("Visual Studio Code" is "Code")."""
    if not _OK:
        return ""
    try:
        from AppKit import NSBundle

        path = name if os.path.isabs(name) else \
            NSWorkspace.sharedWorkspace().fullPathForApplication_(name)
        bundle = NSBundle.bundleWithPath_(path) if path else None
        return str(bundle.bundleIdentifier() or "") if bundle is not None else ""
    except Exception:  # noqa: BLE001
        return ""


def activate_app(name: str) -> str:
    """Bring an already-running app to the front via AppleScript."""
    script = f'tell application "{name}" to activate'
    try:
        subprocess.run(["osascript", "-e", script], check=True,
                       capture_output=True, text=True, timeout=10)
        return f"Activated {name}"
    except Exception as e:  # noqa: BLE001
        return f"Failed to activate {name}: {e}"


def frontmost() -> str:
    if not _OK:
        return ""
    try:
        from ..perception import accessibility as ax
        name = ax.frontmost_app().get("name", "")
        if name:
            return name
    except Exception:
        pass
    app = NSWorkspace.sharedWorkspace().frontmostApplication()
    return app.localizedName() if app else ""


def list_running() -> list[str]:
    if not _OK:
        return []
    try:
        from ..perception import accessibility as ax
        live = [a["name"] for a in ax.list_running_apps() if a.get("name")]
        if live:
            return sorted(set(live))
    except Exception:
        pass
    apps = NSWorkspace.sharedWorkspace().runningApplications()
    names = []
    for a in apps:
        # activationPolicy 0 == regular (has a UI)
        try:
            if a.activationPolicy() == 0 and a.localizedName():
                names.append(str(a.localizedName()))
        except Exception:
            continue
    return sorted(set(names))


if __name__ == "__main__":
    print("Frontmost:", frontmost())
    print("Running UI apps:", ", ".join(list_running()))
