"""Preview and journal marked clone-file renames."""

import sqlite3
import time
from pathlib import Path

from rich.text import Text
from textual import work
from textual.widgets import Static
from textual.worker import get_current_worker

from . import clone_queue, clone_rename
from .clone_compare import _fingerprint
from .clones import CloneError, CloneRegistry
from .tui_bulk_local_rename import BulkLocalRenameScreen
from .tui_clone_rename import CloneRenameCancelled, CloneRenamePreview, _preview
from .tui_files import RenameAnchor, directory_parts


def _preview_all(registry: CloneRegistry, set_name: str, sources: tuple[RenameAnchor, ...],
                 prefix: str, suffix: str) -> tuple[tuple[RenameAnchor, str, CloneRenamePreview], ...]:
    if not sources or len({(source.directory, source.name) for source in sources}) != len(sources):
        raise CloneError("Choose distinct clone files to rename.")
    if any(source.directory != sources[0].directory for source in sources):
        raise CloneError("Marked entries must come from the same directory.")
    if not prefix and not suffix:
        raise CloneError("Enter a prefix or suffix.")
    entries = []
    for source in sources:
        name = f"{prefix}{source.name}{suffix}"
        try:
            if len(directory_parts(name)) != 1 or name == source.name:
                raise CloneError("Enter a valid new name different from the current name.")
            preview = _preview(registry, set_name, source, name)
        except (CloneError, OSError) as exc:
            raise CloneError(f"{source.directory.root / source.name}: {exc}") from exc
        entries.append((source, name, preview))
    if len({name for _, name, _ in entries}) != len(entries):
        raise CloneError("The proposed names are not distinct.")
    first = entries[0][2]
    if any(preview.member_key != first.member_key or preview.members != first.members for _, _, preview in entries):
        raise CloneError("All marked files must be in the same clone member with unchanged mappings.")
    return tuple(entries)


def _same_previews(left: tuple[tuple[RenameAnchor, str, CloneRenamePreview], ...],
                   right: tuple[tuple[RenameAnchor, str, CloneRenamePreview], ...]) -> bool:
    return len(left) == len(right) and all(
        old_source == new_source and old_name == new_name and old_preview == new_preview
        and _fingerprint(old_preview.info) == _fingerprint(new_preview.info)
        for (old_source, old_name, old_preview), (new_source, new_name, new_preview) in zip(left, right)
    )


class BulkCloneRenameScreen(BulkLocalRenameScreen):
    clone_mode = True
    DEFAULT_CSS = """
    BulkCloneRenameScreen { align: center middle; }
    BulkCloneRenameScreen #bulk-local-rename-dialog {
        width: 90%; max-width: 100; height: 85%; max-height: 32;
        background: $surface; border: solid $primary; padding: 1 2;
    }
    BulkCloneRenameScreen #bulk-local-rename-details-scroll { height: 1fr; }
    BulkCloneRenameScreen #bulk-local-rename-status { height: auto; max-height: 5; overflow-y: auto; }
    BulkCloneRenameScreen #bulk-local-rename-actions { height: auto; }
    BulkCloneRenameScreen #bulk-local-rename-actions Button { min-width: 1; margin-right: 1; }
    """

    def __init__(self, registry_path: Path, set_name: str, sources: tuple[RenameAnchor, ...]):
        super().__init__(registry_path, sources)
        self.set_name = set_name
        self.clone_previews: tuple[tuple[RenameAnchor, str, CloneRenamePreview], ...] = ()
        self.current_job: str | None = None

    @work(thread=True, exclusive=True, group="bulk-local-rename-preview", exit_on_error=False)
    def _prepare(self, prefix: str, suffix: str) -> None:
        worker = get_current_worker()
        try:
            registry = CloneRegistry(self.registry_path)
            try:
                with clone_queue.job_lock(registry):
                    previews = _preview_all(registry, self.set_name, self.sources, prefix, suffix)
            finally:
                registry.close()
        except (CloneError, sqlite3.Error, OSError) as exc:
            if not worker.is_cancelled:
                self.app.call_from_thread(self._preview_error, prefix, suffix, str(exc))
            return
        if not worker.is_cancelled:
            self.app.call_from_thread(self._ready_clones, prefix, suffix, previews)

    def _ready_clones(self, prefix: str, suffix: str,
                      previews: tuple[tuple[RenameAnchor, str, CloneRenamePreview], ...]) -> None:
        if self.running or not self._matches_input(prefix, suffix):
            return
        self.clone_previews = previews
        self._ready(prefix, suffix, tuple((source, name) for source, name, _ in previews))
        details = self.query_one("#bulk-local-rename-details", Static)
        description = Text()
        for source, name, _ in previews:
            description.append(f"From: {source.directory.root / source.name}\n"
                               f"To:   {source.directory.root / name}\n\n")
        description.append("Other members to queue:\n")
        for drive_id, member_path, root in previews[0][2].members:
            if (drive_id, member_path) != previews[0][2].member_key:
                description.append(f"  [{drive_id[:8]}] {root or '(not mapped)'} / {member_path}\n")
        details.update(description)

    @work(thread=True, exclusive=True, group="bulk-local-rename", exit_on_error=False)
    def _rename(self, entries: tuple[tuple[RenameAnchor, str], ...], prefix: str, suffix: str) -> None:
        worker = get_current_worker()
        current: RenameAnchor | None = None
        last_report = time.monotonic()

        def checkpoint() -> None:
            nonlocal last_report
            if worker.is_cancelled:
                raise CloneRenameCancelled()
            now = time.monotonic()
            if now - last_report >= 5:
                self.app.call_from_thread(self._status, "Still verifying the current file...")
                last_report = now

        try:
            registry = CloneRegistry(self.registry_path)
            try:
                with clone_queue.job_lock(registry):
                    fresh = _preview_all(registry, self.set_name, self.sources, prefix, suffix)
                    if not _same_previews(self.clone_previews, fresh):
                        raise CloneError("The selection or clone members changed; preview again.")
                    for current, name, preview in self.clone_previews:
                        checkpoint()
                        self.app.call_from_thread(
                            self._status, f"Renaming {len(self.completed) + 1}/{len(entries)}: {current.name}"
                        )
                        latest = _preview(registry, self.set_name, current, name)
                        if latest != preview or _fingerprint(latest.info) != _fingerprint(preview.info):
                            raise CloneError("The selection or clone members changed; review again.")
                        self.current_job = clone_rename.start_file_rename(
                            registry, self.set_name, preview.member_number, preview.path, name, checkpoint,
                            expected_member=preview.member_key, expected_stat=preview.info,
                            expected_members=preview.members,
                        )
                        clone_rename.finish_file_rename(registry, self.current_job, progress=checkpoint)
                        self.completed.append(current.name)
                        self.current_job = None
            finally:
                registry.close()
        except CloneRenameCancelled:
            return
        except (CloneError, sqlite3.Error, OSError) as exc:
            if not worker.is_cancelled:
                location = f" at {current.name}" if current is not None else " before renaming any entries"
                recovery = (f" Rename {self.current_job} is journaled; review it under Renames."
                            if self.current_job else "")
                self.app.call_from_thread(
                    self._failed,
                    f"Renamed {len(self.completed)}/{len(entries)}; stopped{location}: {exc}.{recovery}",
                )
            return
        if not worker.is_cancelled:
            self.app.call_from_thread(self.dismiss, True)
