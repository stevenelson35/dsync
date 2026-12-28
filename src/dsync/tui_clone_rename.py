"""Preview and journal a selected clone-file rename in the browser."""

import os
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path

from rich.text import Text
from textual import on
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Static
from textual.worker import get_current_worker

from . import clone_queue, clone_rename
from .clone_compare import _fingerprint, _member_path
from .clones import CloneError, CloneRegistry
from .tui_files import RenameAnchor, directory_anchor, directory_parts


@dataclass(frozen=True)
class CloneRenamePreview:
    member_number: int
    member_key: tuple[str, str]
    members: tuple[tuple[str, str, str | None], ...]
    path: str
    new_name: str
    info: os.stat_result = field(compare=False)
    description: str


def _preview(registry: CloneRegistry, set_name: str, anchor: RenameAnchor, new_name: str) -> CloneRenamePreview:
    if len(directory_parts(new_name)) != 1 or new_name == anchor.name:
        raise CloneError("Enter one new name different from the current name.")
    if directory_anchor(anchor.directory.root) != anchor.directory:
        raise CloneError("The browser directory changed since the selection.")
    source = anchor.directory.root / anchor.name
    members = registry.members(set_name)
    matches = []
    for number, member in enumerate(members, 1):
        try:
            root = _member_path(member)
        except CloneError:
            continue
        if source.is_relative_to(root) and source != root:
            matches.append((number, member, source.relative_to(root).as_posix()))
    if len(matches) != 1:
        raise CloneError("Select a regular file in exactly one accessible member of the selected clone set.")
    number, member, relative = matches[0]
    selected, root, info = clone_rename.inspect_file_rename(registry, set_name, number, relative, new_name)
    if (member["drive_id"], member["relative_path"]) != (selected["drive_id"], selected["relative_path"]):
        raise CloneError("Clone membership changed; preview again.")
    if root / relative != source:
        raise CloneError("The source drive mapping changed; preview again.")
    expected = (anchor.device, anchor.inode, anchor.mode, anchor.size, anchor.mtime_ns, anchor.ctime_ns)
    current = (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    if current != expected:
        raise CloneError("The selected entry changed since it was selected.")
    targets = [
        f"  {m['drive_name']} [{m['drive_id'][:8]}]: {m['root'] or '(not mapped)'} / {m['relative_path']}"
        for m in members if (m["drive_id"], m["relative_path"]) != (member["drive_id"], member["relative_path"])
    ]
    description = (
        f"Clone set: {set_name}\nFrom: {root / relative}\nTo: {root / Path(relative).parent / new_name}\n"
        f"Queue these members for later confirmation:\n" + "\n".join(targets) +
        "\nExisting names are not overwritten. Directory clone renames are not supported."
    )
    return CloneRenamePreview(
        number, (selected["drive_id"], selected["relative_path"]),
        tuple((m["drive_id"], m["relative_path"], m["root"]) for m in members),
        relative, new_name, info, description,
    )


class CloneRenameCancelled(Exception):
    pass


class CloneRenameScreen(ModalScreen[Path | None]):
    BINDINGS = [("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    CloneRenameScreen { align: center middle; }
    CloneRenameScreen #clone-rename-dialog {
        width: 90%; max-width: 100; height: auto; max-height: 90%;
        background: $surface; border: solid $primary; padding: 1 2;
    }
    CloneRenameScreen #clone-rename-preview { height: auto; max-height: 8; overflow-y: auto; }
    CloneRenameScreen #clone-rename-actions { height: auto; }
    CloneRenameScreen #clone-rename-actions Button { min-width: 1; margin-right: 1; }
    """

    def __init__(self, registry_path: Path, set_name: str, anchor: RenameAnchor, *,
                 quarantine_destination: str | None = None, restoring: bool = False):
        super().__init__()
        if restoring and quarantine_destination is None:
            raise ValueError("A restore requires a fixed destination.")
        self.registry_path, self.set_name, self.anchor = registry_path, set_name, anchor
        self.quarantine_destination = quarantine_destination
        self.restoring = restoring
        self.preview: CloneRenamePreview | None = None
        self.renaming = False
        self.rename_id: str | None = None

    def compose(self) -> ComposeResult:
        with Vertical(id="clone-rename-dialog"):
            title = ("Clone restore" if self.restoring else "Clone quarantine"
                     if self.quarantine_destination is not None else "Clone-file rename")
            yield Static(Text(f"{title}: {self.anchor.directory.root / self.anchor.name}"))
            yield Input(value=self.quarantine_destination or self.anchor.name, placeholder="New name",
                        id="clone-rename-name", disabled=self.quarantine_destination is not None)
            yield Static(
                f"No file is deleted. Preview the selected {'restore' if self.restoring else 'quarantine'} "
                "and separately queued targets."
                if self.quarantine_destination is not None else "Enter a new name, then preview it.",
                id="clone-rename-preview",
            )
            with Horizontal(id="clone-rename-actions"):
                yield Button("Preview", id="clone-rename-preview-button", compact=True)
                action = ("Restore" if self.restoring else "Quarantine"
                          if self.quarantine_destination is not None else "Rename")
                yield Button(action,
                             id="clone-rename-confirm", compact=True, disabled=True)
                yield Button("Cancel", id="clone-rename-cancel", compact=True)

    @on(Input.Changed, "#clone-rename-name")
    def input_changed(self) -> None:
        self.preview = None
        self.query_one("#clone-rename-confirm", Button).disabled = True

    @on(Input.Submitted, "#clone-rename-name")
    @on(Button.Pressed, "#clone-rename-preview-button")
    def preview_rename(self) -> None:
        try:
            registry = CloneRegistry(self.registry_path)
            try:
                preview = _preview(registry, self.set_name, self.anchor, self.query_one("#clone-rename-name", Input).value)
            finally:
                registry.close()
        except (CloneError, sqlite3.Error, OSError) as exc:
            self.preview = None
            self.query_one("#clone-rename-confirm", Button).disabled = True
            self.query_one("#clone-rename-preview", Static).update(Text(str(exc)))
            return
        self.preview = preview
        description = preview.description
        if self.quarantine_destination is not None:
            destination = str(Path(preview.path).with_name(preview.new_name))
            matching = ("Only matching copies with this exact quarantine name can be restored. "
                        if self.restoring else "Only matching copies can be quarantined. ")
            description += (
                f"\nOn each target: {preview.path} -> {destination}\n"
                f"{matching}No file is deleted; other members require separate confirmation under Renames."
            )
        self.query_one("#clone-rename-preview", Static).update(Text(description))
        self.query_one("#clone-rename-confirm", Button).disabled = False

    @on(Button.Pressed, "#clone-rename-confirm")
    def confirm(self) -> None:
        preview = self.preview
        if preview is None or self.renaming:
            return
        if (self.query_one("#clone-rename-name", Input).value != preview.new_name
                or (self.quarantine_destination is not None and preview.new_name != self.quarantine_destination)):
            self.preview = None
            self.query_one("#clone-rename-confirm", Button).disabled = True
            self.query_one("#clone-rename-preview", Static).update("The name changed; preview it again.")
            return
        self.renaming = True
        for selector in ("#clone-rename-name", "#clone-rename-preview-button", "#clone-rename-confirm",
                         "#clone-rename-cancel"):
            self.query_one(selector).disabled = True
        self.query_one("#clone-rename-preview", Static).update("Verifying source...")
        self.app.run_worker(lambda: self._rename(preview), thread=True, exclusive=True,
                            group="clone-rename", exit_on_error=False)

    def _rename(self, preview: CloneRenamePreview) -> None:
        worker = get_current_worker()
        last_report = time.monotonic()

        def heartbeat() -> None:
            nonlocal last_report
            if worker.is_cancelled:
                raise CloneRenameCancelled()
            now = time.monotonic()
            if now - last_report >= 5:
                self.app.call_from_thread(self._status, "Still verifying the source file...")
                last_report = now

        try:
            heartbeat()
            registry = CloneRegistry(self.registry_path)
            try:
                with clone_queue.job_lock(registry):
                    fresh = _preview(registry, self.set_name, self.anchor, preview.new_name)
                    if fresh != preview or _fingerprint(fresh.info) != _fingerprint(preview.info):
                        raise CloneError("The selection or clone members changed; preview again.")
                    rename_id = clone_rename.start_file_rename(
                        registry, self.set_name, preview.member_number, preview.path, preview.new_name,
                        progress=heartbeat, expected_member=preview.member_key, expected_stat=preview.info,
                        expected_members=preview.members,
                    )
                    self.rename_id = rename_id
                    if not worker.is_cancelled:
                        self.app.call_from_thread(self._status, f"Journaled {rename_id}; renaming source...")
                    heartbeat()
                    clone_rename.finish_file_rename(registry, rename_id, progress=heartbeat)
            finally:
                registry.close()
        except CloneRenameCancelled:
            return
        except (CloneError, sqlite3.Error, OSError) as exc:
            if not worker.is_cancelled:
                self.app.call_from_thread(self._failed, str(exc))
            return
        if not worker.is_cancelled:
            self.app.call_from_thread(self.dismiss, self.anchor.directory.root / preview.new_name)

    def _status(self, message: str) -> None:
        self.query_one("#clone-rename-preview", Static).update(Text(message))

    def _failed(self, message: str) -> None:
        self.renaming = False
        self.preview = None
        for selector in ("#clone-rename-name", "#clone-rename-preview-button", "#clone-rename-cancel"):
            self.query_one(selector).disabled = False
        if self.quarantine_destination is not None:
            self.query_one("#clone-rename-name", Input).disabled = True
        detail = f" Journaled job {self.rename_id}; review it under Renames." if self.rename_id else ""
        self._status(message + detail)

    @on(Button.Pressed, "#clone-rename-cancel")
    def action_cancel(self) -> None:
        if not self.renaming:
            self.dismiss(None)
