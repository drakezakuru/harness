"""Operate the real GTK dialog over AT-SPI, scoped to the app process."""
import sys
import time

from gi.repository import GLib
import pyatspi


def descendants(node):
    for child in node:
        if child is not None:
            yield child
            yield from descendants(child)


def showing(node):
    return node.getState().contains(pyatspi.STATE_SHOWING)


def matching_dialogs(pid, title, verb):
    desktop = pyatspi.Registry.getDesktop(0)
    for app in desktop:
        if app is None or app.get_process_id() != pid:
            continue
        for dialog in app:
            if dialog is None or not showing(dialog):
                continue
            # The X11 title used by the caller can differ from the accessible
            # name of a GTK MessageDialog (its accessible role can be Alert).
            if dialog.name == title or (verb == "button" and dialog.getRole() in (pyatspi.ROLE_ALERT, pyatspi.ROLE_DIALOG)):
                yield dialog


def operate(dialog, verb, value):
    for child in descendants(dialog):
        state = child.getState()
        if not (state.contains(pyatspi.STATE_SHOWING) and state.contains(pyatspi.STATE_ENABLED)):
            continue
        if child.getRole() == pyatspi.ROLE_PUSH_BUTTON:
            if (verb == "button" and child.name == value) or (
                verb == "accept-picker" and child.name.replace("_", "") in {"Open", "Select", "Choose", "OK"}
            ):
                return child.queryAction().doAction(0)
        if verb == "picker-row-position" and child.name == value:
            rect = child.queryComponent().getExtents(pyatspi.DESKTOP_COORDS)
            if rect.width > 0 and rect.height > 0:
                print(rect.x + rect.width // 2, rect.y + rect.height // 2)
                return True
        if verb == "location" and state.contains(pyatspi.STATE_FOCUSED) and state.contains(pyatspi.STATE_EDITABLE):
            # GTK has realized and focused its path entry. Set the complete path
            # at once to avoid racing GtkEntryCompletion as keys are sent.
            child.queryEditableText().setTextContents(value)
            return child.queryText().getText(0, -1) == value
    return False


pid, title, verb, value = sys.argv[1:]
if verb not in ("button", "location", "accept-picker", "picker-row-position"):
    sys.exit("Expected a native GTK button or location operation")
deadline = time.monotonic() + 10
while time.monotonic() < deadline:
    try:
        for dialog in matching_dialogs(int(pid), title, verb):
            if operate(dialog, verb, value):
                sys.exit(0)
    except (RuntimeError, LookupError, GLib.Error, NotImplementedError):
        # It is normal for toolkit children to be replaced during realization.
        pass
    time.sleep(0.15)
for dialog in matching_dialogs(int(pid), title, verb):
    if verb in ("accept-picker", "button"):
        buttons = [(child.getRoleName(), showing(child), child.getState().contains(pyatspi.STATE_ENABLED),
                    child.name in {value, "Cancel", "Allow once", "Open", "Select", "Choose", "OK"})
                   for child in descendants(dialog) if child.getRole() == pyatspi.ROLE_PUSH_BUTTON]
        print(f"Native dialog controls: {buttons!r}", file=sys.stderr)
sys.exit(f"No visible GTK {title!r} dialog with an actionable {verb}")
