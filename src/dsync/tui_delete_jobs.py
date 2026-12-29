"""Review and confirm journaled clone deletions."""

import json
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Literal

from rich.text import Text
from textual import on, work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen, Screen
from textual.widgets import Button, Footer, Header, Input, OptionList, Static
from textual.widgets.option_list import Option
from textual.worker import get_current_worker

from . import clone_delete, clone_directory_delete, clone_queue
from .clones import CloneError, CloneRegistry


@dataclass(frozen=True)
class DeletionTarget:
    id: str
    drive_id: str
    name: str | None
    member_path: str
    root: str | None
    status: str


@dataclass(frozen=True)
class DeletionPreview:
    id: str
    set_name: str
    path: str
    original: str
    staged: str
    size: int
    digest: str
    cancelled: bool
    targets: tuple[DeletionTarget, ...]
    is_directory: bool = False
    is_ordinary: bool = False


def _preview(registry: CloneRegistry, deletion_id: str, is_directory: bool = False) -> DeletionPreview:
    if is_directory:
        job = clone_directory_delete.describe_directory_deletion(registry, deletion_id)
        target_rows = clone_directory_delete.directory_deletion_targets(registry, job["id"])
        size = sum(record[2] for record in
                   (json.loads(line) for line in job["manifest"].splitlines() if line)
                   if record[0] == "file")
    else:
        job = clone_delete.describe_deletion(registry, deletion_id)
        target_rows = clone_delete.targets(registry, job["id"])
        size = job["size"]
    targets = tuple(
        DeletionTarget(t["id"], t["drive_id"], t["drive_name"], t["member_path"], t["root"], t["status"])
        for t in target_rows
    )
    return DeletionPreview(
        job["id"], job["name"], job["path"], job["original_path"], job["staging_path"],
        size, job["digest"], bool(job["cancelled"]), targets, is_directory,
        not is_directory and job["path"] == job["original_path"],
    )


def _describe(preview: DeletionPreview) -> Text:
    kind = (
        "Directory deletion" if preview.is_directory
        else "Ordinary file deletion" if preview.is_ordinary
        else "Quarantined file deletion"
    )
    original_label = "Source" if preview.is_ordinary else "Original"
    result = Text(
        f"{kind} {preview.id}{' (cancelled)' if preview.cancelled else ''}\n"
        f"{preview.set_name}: {preview.path}\n{original_label}: {preview.original}\nStaged: {preview.staged}\n"
        f"{preview.size:,} file bytes; SHA-256 {preview.digest}\n\nTargets:\n"
    )
    for target in preview.targets:
        result.append(f"  {target.name or '(missing member)'} [{target.drive_id[:8]}]: {target.status}\n"
                      f"    {target.root or '(not mapped)'} / {target.member_path}\n"
                      f"    Target ID: {target.id}\n")
    return result


def _apply_deletion(registry: CloneRegistry, preview: DeletionPreview,
                    progress: Callable[[str], None], checkpoint: Callable[[], None]) -> int:
    if preview.is_directory:
        return clone_directory_delete.apply_directory_deletion(
            registry, preview.id, progress=progress, checkpoint=checkpoint
        )
    return clone_delete.apply_deletion(registry, preview.id, progress=progress, checkpoint=checkpoint)


def _cancel_deletion(registry: CloneRegistry, preview: DeletionPreview) -> None:
    if preview.is_directory:
        clone_directory_delete.cancel_directory_deletion(registry, preview.id)
    else:
        clone_delete.cancel_deletion(registry, preview.id)


def _reconcile_deletion(registry: CloneRegistry, preview: DeletionPreview, target_id: str) -> None:
    if preview.is_directory:
        clone_directory_delete.reconcile_missing_directory_deletion(registry, preview.id, target_id)
    else:
        clone_delete.reconcile_missing(registry, preview.id, target_id)


Action = Literal["apply", "cancel", "reconcile"]


class DeletionStopped(Exception):
    pass


class DeletionPaused(Exception):
    pass


class ConfirmDeletionScreen(ModalScreen[str | None]):
    BINDINGS = [("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    ConfirmDeletionScreen { align: center middle; }
    ConfirmDeletionScreen #deletion-confirm-dialog {
        width: 90%; max-width: 100; height: 85%; max-height: 32;
        background: $surface; border: solid $error; padding: 1 2;
    }
    ConfirmDeletionScreen #deletion-confirm-details { height: 1fr; }
    ConfirmDeletionScreen #deletion-confirm-actions { height: auto; }
    ConfirmDeletionScreen #deletion-confirm-actions Button { min-width: 1; margin-right: 1; }
    """

    def __init__(self, preview: DeletionPreview, action: Action):
        super().__init__()
        self.preview, self.operation = preview, action

    def compose(self) -> ComposeResult:
        verb = {"apply": "DELETE", "cancel": "CANCEL", "reconcile": "RECONCILE"}[self.operation]
        with Vertical(id="deletion-confirm-dialog"):
            yield Static(Text(f"Review deletion: {self.operation}"))
            with VerticalScroll(id="deletion-confirm-details"):
                yield Static(_describe(self.preview))
                if self.operation == "apply":
                    targets = "directory trees" if self.preview.is_directory else "files"
                    yield Static(
                        f"IRREVERSIBLE: matching quarantined {targets} on ALL available targets, including the "
                        "selected member, will be permanently deleted without a recycle bin."
                    )
                elif self.operation == "cancel":
                    yield Static(
                        "Cancel remaining targets without restoring earlier deletions. Remaining members "
                        "must be online and have no staging entry."
                    )
                else:
                    yield Static(
                        "A missing entry may have been deleted or moved. Inspect the target and all "
                        "three names before recording your resolution; this does not prove deletion."
                    )
            if self.operation == "reconcile":
                yield Input(placeholder="Pending or staged target ID", id="deletion-target")
            yield Input(placeholder=f"Type {verb}", id="deletion-confirmation")
            with Horizontal(id="deletion-confirm-actions"):
                yield Button("Confirm", id="deletion-confirm", variant="error", compact=True, disabled=True)
                yield Button("Cancel", id="deletion-confirm-cancel", compact=True)

    @on(Input.Changed)
    def changed(self) -> None:
        verb = {"apply": "DELETE", "cancel": "CANCEL", "reconcile": "RECONCILE"}[self.operation]
        valid = self.query_one("#deletion-confirmation", Input).value == verb
        if self.operation == "reconcile":
            target_id = self.query_one("#deletion-target", Input).value
            matches = [t for t in self.preview.targets if t.status in ("pending", "staged")
                       and t.id.startswith(target_id)]
            valid = valid and len(target_id) >= 4 and len(matches) == 1
        self.query_one("#deletion-confirm", Button).disabled = not valid

    @on(Button.Pressed, "#deletion-confirm")
    def confirm(self) -> None:
        if not self.query_one("#deletion-confirm", Button).disabled:
            target = self.query_one("#deletion-target", Input).value if self.operation == "reconcile" else ""
            self.dismiss(target)

    @on(Button.Pressed, "#deletion-confirm-cancel")
    def action_cancel(self) -> None:
        self.dismiss(None)


class ConfirmBulkDeletionScreen(ModalScreen[bool]):
    BINDINGS = [("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    ConfirmBulkDeletionScreen { align: center middle; }
    ConfirmBulkDeletionScreen #bulk-deletion-confirm-dialog {
        width: 90%; max-width: 100; height: 85%; max-height: 32;
        background: $surface; border: solid $error; padding: 1 2;
    }
    ConfirmBulkDeletionScreen #bulk-deletion-confirm-details { height: 1fr; }
    ConfirmBulkDeletionScreen #bulk-deletion-confirm-actions { height: auto; }
    ConfirmBulkDeletionScreen #bulk-deletion-confirm-actions Button { min-width: 1; margin-right: 1; }
    """

    def __init__(self, previews: tuple[DeletionPreview, ...]):
        super().__init__()
        self.previews = previews

    def compose(self) -> ComposeResult:
        with Vertical(id="bulk-deletion-confirm-dialog"):
            yield Static(Text(f"Review {len(self.previews):,} deletion job(s)"))
            with VerticalScroll(id="bulk-deletion-confirm-details"):
                yield Static(
                    "IRREVERSIBLE: applying these exact jobs permanently deletes matching ordinary or quarantined "
                    "files, or directory trees "
                    "on their available targets, without a recycle bin. The batch stops at the first error; "
                    "earlier deletions remain. Jobs created after this preview are not included."
                )
                details = Text()
                for preview in self.previews:
                    details.append_text(_describe(preview))
                    details.append("\n\n")
                yield Static(details, id="bulk-deletion-jobs-details")
            yield Input(placeholder="Type DELETE", id="bulk-deletion-confirmation")
            with Horizontal(id="bulk-deletion-confirm-actions"):
                yield Button("Apply reviewed jobs", id="bulk-deletion-confirm", variant="error",
                             compact=True, disabled=True)
                yield Button("Cancel", id="bulk-deletion-cancel", compact=True)

    @on(Input.Changed, "#bulk-deletion-confirmation")
    def changed(self) -> None:
        self.query_one("#bulk-deletion-confirm", Button).disabled = (
            self.query_one("#bulk-deletion-confirmation", Input).value != "DELETE"
        )

    @on(Button.Pressed, "#bulk-deletion-confirm")
    def confirm(self) -> None:
        if not self.query_one("#bulk-deletion-confirm", Button).disabled:
            self.dismiss(True)

    @on(Button.Pressed, "#bulk-deletion-cancel")
    def action_cancel(self) -> None:
        self.dismiss(False)


class DeletionJobsScreen(Screen):
    BINDINGS = [("escape", "back", "Dashboard")]
    DEFAULT_CSS = """
    DeletionJobsScreen #deletion-jobs-columns { height: 1fr; }
    DeletionJobsScreen #deletion-list-column, DeletionJobsScreen #deletion-detail-column {
        width: 1fr; border: solid $primary; padding: 0 1;
    }
    DeletionJobsScreen #deletion-list, DeletionJobsScreen #deletion-detail-scroll { height: 1fr; }
    DeletionJobsScreen #deletion-status { height: auto; max-height: 6; overflow-y: auto; }
    DeletionJobsScreen .deletion-actions { height: auto; }
    DeletionJobsScreen .deletion-actions Button { min-width: 1; margin-right: 1; }
    """

    def __init__(self, registry_path: Path, set_name: str):
        super().__init__()
        self.registry_path, self.set_name = registry_path, set_name
        self.jobs: list[tuple[str, str, int, bool, bool]] = []
        self.preview: DeletionPreview | None = None
        self.selected_id: str | None = None
        self.selected_is_directory = False
        self.running = False
        self.pause_requested = threading.Event()

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static(Text(f"Clone deletion jobs: {self.set_name}"))
        with Horizontal(id="deletion-jobs-columns"):
            with Vertical(id="deletion-list-column"):
                yield Static("Select a deletion")
                yield OptionList(id="deletion-list", markup=False)
            with Vertical(id="deletion-detail-column"):
                with VerticalScroll(id="deletion-detail-scroll"):
                    yield Static("", id="deletion-details")
                yield Static("", id="deletion-status")
                with Horizontal(classes="deletion-actions"):
                    yield Button("Apply...", id="deletion-apply", compact=True, disabled=True)
                    yield Button("Cancel job...", id="deletion-cancel", compact=True, disabled=True)
                    yield Button("Pause", id="deletion-pause", compact=True, disabled=True)
                with Horizontal(classes="deletion-actions"):
                    yield Button("Reconcile...", id="deletion-reconcile", compact=True, disabled=True)
                    yield Button("Refresh", id="deletion-refresh", compact=True)
                    yield Button("Back", id="deletion-back", compact=True)
                with Horizontal(classes="deletion-actions"):
                    yield Button("Apply pending jobs...", id="deletion-apply-all", compact=True, disabled=True)
        yield Footer()

    def on_mount(self) -> None:
        self.load_jobs()

    def load_jobs(self) -> None:
        self.preview = None
        self.jobs = []
        for selector in ("#deletion-apply", "#deletion-cancel", "#deletion-reconcile", "#deletion-apply-all"):
            self.query_one(selector, Button).disabled = True
        self.query_one("#deletion-list", OptionList).clear_options()
        self.query_one("#deletion-details", Static).update("Loading deletions...")
        self._load()

    @work(thread=True, exclusive=True, group="deletion-load", exit_on_error=False)
    def _load(self) -> None:
        worker = get_current_worker()
        try:
            registry = CloneRegistry(self.registry_path)
            try:
                jobs = [
                    (r["id"], r["path"], r["pending"] or 0, bool(r["cancelled"]), False)
                    for r in clone_delete.deletions(registry) if r["name"] == self.set_name
                ]
                jobs.extend(
                    (r["id"], r["path"], r["pending"] or 0, bool(r["cancelled"]), True)
                    for r in clone_directory_delete.directory_deletions(registry)
                    if r["name"] == self.set_name
                )
            finally:
                registry.close()
        except (CloneError, sqlite3.Error, OSError) as exc:
            if not worker.is_cancelled:
                self.app.call_from_thread(self._error, str(exc))
            return
        if not worker.is_cancelled:
            self.app.call_from_thread(self._show_jobs, jobs)

    def _show_jobs(self, jobs: list[tuple[str, str, int, bool, bool]]) -> None:
        self.jobs = jobs
        self.query_one("#deletion-apply-all", Button).disabled = not any(
            pending and not cancelled for _, _, pending, cancelled, _ in jobs
        )
        options = self.query_one("#deletion-list", OptionList)
        options.add_options([
            Option(Text(f"{'[directory] ' if is_directory else ''}{path} "
                        f"({'cancelled' if cancelled else f'{pending} pending'}) [{job_id[:8]}]"))
            for job_id, path, pending, cancelled, is_directory in jobs
        ])
        if jobs:
            index = next((i for i, job in enumerate(jobs) if job[0] == self.selected_id), 0)
            options.highlighted = index
            self.load_preview(jobs[index][0], jobs[index][4])
        else:
            self.selected_id = None
            self.query_one("#deletion-details", Static).update("No deletions in this clone set.")

    @on(OptionList.OptionHighlighted, "#deletion-list")
    def select_job(self, event: OptionList.OptionHighlighted) -> None:
        if not self.running and event.option_index < len(self.jobs):
            job = self.jobs[event.option_index]
            self.load_preview(job[0], job[4])

    def load_preview(self, deletion_id: str, is_directory: bool = False) -> None:
        self.selected_id = deletion_id
        self.selected_is_directory = is_directory
        self.preview = None
        for selector in ("#deletion-apply", "#deletion-cancel", "#deletion-reconcile"):
            self.query_one(selector, Button).disabled = True
        self._read_preview(deletion_id, is_directory)

    @work(thread=True, exclusive=True, group="deletion-preview", exit_on_error=False)
    def _read_preview(self, deletion_id: str, is_directory: bool) -> None:
        worker = get_current_worker()
        try:
            registry = CloneRegistry(self.registry_path)
            try:
                preview = _preview(registry, deletion_id, is_directory)
            finally:
                registry.close()
        except (CloneError, sqlite3.Error, OSError) as exc:
            if not worker.is_cancelled:
                self.app.call_from_thread(self._error, str(exc))
            return
        if not worker.is_cancelled:
            self.app.call_from_thread(self._show_preview, preview)

    def _show_preview(self, preview: DeletionPreview) -> None:
        if self.selected_id != preview.id or self.selected_is_directory != preview.is_directory or self.running:
            return
        self.preview = preview
        self.query_one("#deletion-details", Static).update(_describe(preview))
        pending = not preview.cancelled and any(t.status != "completed" for t in preview.targets)
        self.query_one("#deletion-apply", Button).disabled = not pending
        self.query_one("#deletion-cancel", Button).disabled = not pending
        self.query_one("#deletion-reconcile", Button).disabled = (
            preview.cancelled or not any(t.status in ("pending", "staged") for t in preview.targets)
        )

    @on(Button.Pressed, "#deletion-apply")
    def apply(self) -> None:
        self._confirm("apply")

    @on(Button.Pressed, "#deletion-cancel")
    def cancel_job(self) -> None:
        self._confirm("cancel")

    @on(Button.Pressed, "#deletion-reconcile")
    def reconcile(self) -> None:
        self._confirm("reconcile")

    def _confirm(self, action: Action) -> None:
        preview = self.preview
        if self.running or preview is None:
            return

        def confirmed(target: str | None) -> None:
            if target is not None:
                self.running = True
                self.pause_requested.clear()
                for selector in ("#deletion-list", "#deletion-apply", "#deletion-cancel", "#deletion-reconcile",
                                 "#deletion-apply-all", "#deletion-refresh", "#deletion-back"):
                    self.query_one(selector).disabled = True
                self.query_one("#deletion-pause", Button).disabled = action != "apply"
                self._status("Working...")
                self._run(preview, action, target)

        self.app.push_screen(ConfirmDeletionScreen(preview, action), confirmed)

    @on(Button.Pressed, "#deletion-apply-all")
    def apply_all(self) -> None:
        if self.running or not any(pending and not cancelled for _, _, pending, cancelled, _ in self.jobs):
            return
        self.running = True
        self.pause_requested.clear()
        for selector in ("#deletion-list", "#deletion-apply", "#deletion-cancel", "#deletion-reconcile",
                         "#deletion-apply-all", "#deletion-refresh", "#deletion-back"):
            self.query_one(selector).disabled = True
        self._status("Preparing pending jobs for review...")
        self._prepare_bulk()

    @work(thread=True, exclusive=True, group="deletion-run", exit_on_error=False)
    def _prepare_bulk(self) -> None:
        worker = get_current_worker()
        try:
            registry = CloneRegistry(self.registry_path)
            try:
                with clone_queue.job_lock(registry):
                    previews = tuple(
                        [
                            _preview(registry, job["id"]) for job in clone_delete.deletions(registry)
                            if job["name"] == self.set_name and job["pending"] and not job["cancelled"]
                        ] + [
                            _preview(registry, job["id"], True)
                            for job in clone_directory_delete.directory_deletions(registry)
                            if job["name"] == self.set_name and job["pending"] and not job["cancelled"]
                        ]
                    )
            finally:
                registry.close()
        except (CloneError, sqlite3.Error, OSError) as exc:
            if not worker.is_cancelled:
                self.app.call_from_thread(self._finished, f"Could not prepare jobs: {exc}")
            return
        if not worker.is_cancelled:
            if previews:
                self.app.call_from_thread(self._confirm_bulk, previews)
            else:
                self.app.call_from_thread(self._finished, "No pending deletion jobs.")

    def _confirm_bulk(self, previews: tuple[DeletionPreview, ...]) -> None:
        def confirmed(accept: bool | None) -> None:
            if accept:
                self.query_one("#deletion-pause", Button).disabled = False
                self._status("Checking reviewed jobs...")
                self._run_bulk(previews)
            else:
                self._finished("No jobs applied.")

        self.app.push_screen(ConfirmBulkDeletionScreen(previews), confirmed)

    @work(thread=True, exclusive=True, group="deletion-run", exit_on_error=False)
    def _run_bulk(self, previews: tuple[DeletionPreview, ...]) -> None:
        worker = get_current_worker()
        completed = pending_targets = 0
        current: DeletionPreview | None = None
        last_report = time.monotonic()

        def checkpoint() -> None:
            nonlocal last_report
            if worker.is_cancelled:
                raise DeletionStopped()
            if self.pause_requested.is_set():
                raise DeletionPaused()
            now = time.monotonic()
            if now - last_report >= 5:
                self.app.call_from_thread(self._status, "Still verifying; pause is available.")
                last_report = now

        def progress(message: str) -> None:
            checkpoint()
            self.app.call_from_thread(self._status, message)

        try:
            registry = CloneRegistry(self.registry_path)
            try:
                with clone_queue.job_lock(registry):
                    for current in previews:
                        checkpoint()
                        if _preview(registry, current.id, current.is_directory) != current:
                            raise CloneError("Deletion or mappings changed since preview; refresh and review again.")
                    for current in previews:
                        checkpoint()
                        if _preview(registry, current.id, current.is_directory) != current:
                            raise CloneError("Deletion or mappings changed since preview; refresh and review again.")
                        progress(f"Job {completed + 1}/{len(previews)}: {current.path}")
                        pending_targets += _apply_deletion(registry, current, progress, checkpoint)
                        completed += 1
            finally:
                registry.close()
            result = f"Processed {completed}/{len(previews)} job(s); {pending_targets} target(s) remain pending."
        except DeletionStopped:
            return
        except DeletionPaused:
            result = (f"Paused after {completed}/{len(previews)} job(s); the current job may be partially applied. "
                      "Review target states before confirming again.")
        except (CloneError, sqlite3.Error, OSError) as exc:
            location = f" at {current.path} [{current.id}]" if current is not None else ""
            result = (f"Stopped after {completed}/{len(previews)} job(s){location}: {exc}. "
                      "The current job may be partially applied; review target states.")
        if not worker.is_cancelled:
            self.app.call_from_thread(self._finished, result)

    @work(thread=True, exclusive=True, group="deletion-run", exit_on_error=False)
    def _run(self, preview: DeletionPreview, action: Action, target: str) -> None:
        worker = get_current_worker()
        last_report = time.monotonic()

        def checkpoint() -> None:
            nonlocal last_report
            if worker.is_cancelled:
                raise DeletionStopped()
            if self.pause_requested.is_set():
                raise DeletionPaused()
            now = time.monotonic()
            if now - last_report >= 5:
                self.app.call_from_thread(self._status, "Still verifying; pause is available.")
                last_report = now

        def progress(message: str) -> None:
            checkpoint()
            self.app.call_from_thread(self._status, message)

        try:
            if worker.is_cancelled:
                return
            registry = CloneRegistry(self.registry_path)
            try:
                with clone_queue.job_lock(registry):
                    if _preview(registry, preview.id, preview.is_directory) != preview:
                        raise CloneError("Deletion or mappings changed since preview; refresh and review again.")
                    if action == "apply":
                        remaining = _apply_deletion(registry, preview, progress, checkpoint)
                        result = (f"{remaining} target(s) remain pending; inspect and retry."
                                  if remaining else "All targets resolved.")
                    elif action == "cancel":
                        _cancel_deletion(registry, preview)
                        result = "Remaining targets cancelled; no files were changed."
                    else:
                        _reconcile_deletion(registry, preview, target)
                        result = "Target recorded as resolved; no files were changed."
            finally:
                registry.close()
        except DeletionStopped:
            return
        except DeletionPaused:
            result = "Paused. Review target states and names; applying again requires confirmation."
        except (CloneError, sqlite3.Error, OSError) as exc:
            result = f"Could not complete deletion operation: {exc}"
        if not worker.is_cancelled:
            self.app.call_from_thread(self._finished, result)

    def _status(self, message: str) -> None:
        self.query_one("#deletion-status", Static).update(Text(message))

    def _finished(self, message: str) -> None:
        self.running = False
        self.query_one("#deletion-pause", Button).disabled = True
        for selector in ("#deletion-list", "#deletion-refresh", "#deletion-back"):
            self.query_one(selector).disabled = False
        self._status(message)
        self.load_jobs()

    def _error(self, message: str) -> None:
        self.preview = None
        self.query_one("#deletion-details", Static).update(Text(f"Cannot load deletion: {message}"))

    @on(Button.Pressed, "#deletion-refresh")
    def refresh_jobs(self) -> None:
        if not self.running:
            self.load_jobs()

    @on(Button.Pressed, "#deletion-pause")
    def pause(self) -> None:
        if self.running:
            self.pause_requested.set()
            self.query_one("#deletion-pause", Button).disabled = True
            self._status("Pause requested; stopping at a safe checkpoint...")

    @on(Button.Pressed, "#deletion-back")
    def action_back(self) -> None:
        if not self.running:
            self.dismiss(None)
