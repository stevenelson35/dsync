"""Review and resume interrupted copies into clone members."""

import sqlite3
from dataclasses import dataclass
from pathlib import Path

from rich.text import Text
from textual import on, work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen, Screen
from textual.widgets import Button, Footer, Header, OptionList, Static
from textual.widgets.option_list import Option
from textual.worker import get_current_worker

from . import clone_copy, clone_queue
from .clones import CloneError, CloneRegistry


@dataclass(frozen=True)
class CopyPreview:
    id: str
    set_name: str
    source: str
    path: str
    size: int
    digest: str
    drive_id: str
    drive_name: str
    member_path: str
    root: str | None
    status: str
    members: tuple[tuple[str, str, str | None], ...]
    description: str
    cancelled: bool


def _preview(registry: CloneRegistry, copy_id: str) -> CopyPreview:
    copy = clone_copy.describe_copy(registry, copy_id)
    member = clone_queue._member(registry, copy["set_id"], copy["drive_id"], copy["member_path"])
    members = registry.members(copy["name"])
    keys = {(m["drive_id"], m["relative_path"]) for m in members}
    if len(keys) < 2 or (copy["drive_id"], copy["member_path"]) not in keys:
        raise CloneError("The clone membership changed; review the registry before resuming.")
    targets = [
        f"  {m['drive_name']} [{m['drive_id'][:8]}]: {m['root'] or '(not mapped)'} / {m['relative_path']}"
        for m in members if (m["drive_id"], m["relative_path"]) != (copy["drive_id"], copy["member_path"])
    ]
    cancelled = bool(registry.conn.execute(
        "SELECT 1 FROM clone_job_cancellations WHERE job_id=?", (copy["id"],)
    ).fetchone())
    description = (
        f"Copy {copy['id']}  ({copy['status']})\nSource: {copy['source_path']}\n"
        f"Destination: {copy['drive_name']} [{copy['drive_id'][:8]}]: "
        f"{member['root'] or '(not mapped)'} / {copy['member_path']} / {copy['path']}\n"
        f"{copy['size']:,} bytes; SHA-256 {copy['digest']}\n\n" +
        ("Propagation was cancelled for these members:\n" if cancelled else
         "Queue these members for later confirmation:\n") + "\n".join(targets) +
        "\n\nThe original remains in place. Different destination files are not overwritten."
    )
    if cancelled:
        description += ("\nThe associated propagation job was cancelled." if copy["status"] == "queued" else
                        "\nThe associated propagation job was cancelled; this copy cannot be resumed.")
    return CopyPreview(
        copy["id"], copy["name"], copy["source_path"], copy["path"], copy["size"], copy["digest"],
        copy["drive_id"], copy["drive_name"], copy["member_path"], member["root"], copy["status"],
        tuple((m["drive_id"], m["relative_path"], m["root"]) for m in members), description, cancelled,
    )


class ConfirmCopyResumeScreen(ModalScreen[bool]):
    BINDINGS = [("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    ConfirmCopyResumeScreen { align: center middle; }
    ConfirmCopyResumeScreen #copy-resume-dialog {
        width: 90%; max-width: 100; height: 80%; max-height: 28;
        background: $surface; border: solid $primary; padding: 1 2;
    }
    ConfirmCopyResumeScreen #copy-resume-details { height: 1fr; }
    ConfirmCopyResumeScreen #copy-resume-actions { height: auto; }
    ConfirmCopyResumeScreen #copy-resume-actions Button { margin-right: 1; }
    """

    def __init__(self, preview: CopyPreview):
        super().__init__()
        self.preview = preview

    def compose(self) -> ComposeResult:
        with Vertical(id="copy-resume-dialog"):
            yield Static("Review this copy before resuming")
            with VerticalScroll(id="copy-resume-details"):
                yield Static(Text(self.preview.description))
                yield Static("Resume the copy and queue propagation?")
            with Horizontal(id="copy-resume-actions"):
                yield Button("Confirm", id="copy-resume-confirm", variant="warning")
                yield Button("Cancel", id="copy-resume-cancel")

    @on(Button.Pressed, "#copy-resume-confirm")
    def confirm(self) -> None:
        self.dismiss(True)

    @on(Button.Pressed, "#copy-resume-cancel")
    def action_cancel(self) -> None:
        self.dismiss(False)


class CopyCancelled(Exception):
    pass


class CopyJobsScreen(Screen):
    BINDINGS = [("escape", "back", "Dashboard")]
    DEFAULT_CSS = """
    CopyJobsScreen #copy-jobs-columns { height: 1fr; }
    CopyJobsScreen #copy-jobs-list-column, CopyJobsScreen #copy-jobs-detail-column {
        width: 1fr; border: solid $primary; padding: 0 1;
    }
    CopyJobsScreen #copy-jobs-list, CopyJobsScreen #copy-jobs-detail-scroll { height: 1fr; }
    CopyJobsScreen #copy-jobs-status { height: auto; max-height: 7; overflow-y: auto; }
    CopyJobsScreen #copy-jobs-actions { height: auto; }
    CopyJobsScreen #copy-jobs-actions Button { min-width: 1; margin-right: 1; }
    """

    def __init__(self, registry_path: Path, set_name: str):
        super().__init__()
        self.registry_path, self.set_name = registry_path, set_name
        self.jobs: list[tuple[str, str]] = []
        self.preview: CopyPreview | None = None
        self.selected_id: str | None = None
        self.running = False

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static(Text(f"Interrupted copies: {self.set_name}"))
        with Horizontal(id="copy-jobs-columns"):
            with Vertical(id="copy-jobs-list-column"):
                yield Static("Select a pending copy")
                yield OptionList(id="copy-jobs-list", markup=False)
            with Vertical(id="copy-jobs-detail-column"):
                with VerticalScroll(id="copy-jobs-detail-scroll"):
                    yield Static("", id="copy-jobs-details")
                yield Static("", id="copy-jobs-status")
                with Horizontal(id="copy-jobs-actions"):
                    yield Button("Resume", id="copy-jobs-apply", compact=True, disabled=True)
                    yield Button("Refresh", id="copy-jobs-refresh", compact=True)
                    yield Button("Back", id="copy-jobs-back", compact=True)
        yield Footer()

    def on_mount(self) -> None:
        self.load_jobs()

    def load_jobs(self) -> None:
        self.preview = None
        self.query_one("#copy-jobs-apply", Button).disabled = True
        self.query_one("#copy-jobs-list", OptionList).clear_options()
        self.query_one("#copy-jobs-details", Static).update("Loading copies...")
        self._load()

    @work(thread=True, exclusive=True, group="copy-jobs-load", exit_on_error=False)
    def _load(self) -> None:
        worker = get_current_worker()
        try:
            registry = CloneRegistry(self.registry_path)
            try:
                set_id = registry.get_set(self.set_name)["id"]
                jobs = [(row["id"], row["path"]) for row in clone_copy.copies(registry)
                        if row["set_id"] == set_id and row["status"] == "pending"]
                count = registry.conn.execute(
                    "SELECT COUNT(*) FROM clone_copies WHERE set_id=? AND status='pending'", (set_id,)
                ).fetchone()[0]
                if count != len(jobs):
                    raise CloneError("Some copies have missing destination members; review the registry.")
            finally:
                registry.close()
        except (CloneError, sqlite3.Error, OSError) as exc:
            if not worker.is_cancelled:
                self.app.call_from_thread(self._error, str(exc))
            return
        if not worker.is_cancelled:
            self.app.call_from_thread(self._show_jobs, jobs)

    def _show_jobs(self, jobs: list[tuple[str, str]]) -> None:
        self.jobs = jobs
        options = self.query_one("#copy-jobs-list", OptionList)
        options.add_options([Option(Text(f"{path} [{job_id[:8]}]")) for job_id, path in jobs])
        if jobs:
            index = next((i for i, job in enumerate(jobs) if job[0] == self.selected_id), 0)
            options.highlighted = index
            self.load_preview(jobs[index][0])
        else:
            self.selected_id = None
            self.query_one("#copy-jobs-details", Static).update("No pending copies in this clone set.")

    @on(OptionList.OptionHighlighted, "#copy-jobs-list")
    def select_job(self, event: OptionList.OptionHighlighted) -> None:
        if not self.running and event.option_index < len(self.jobs):
            self.load_preview(self.jobs[event.option_index][0])

    def load_preview(self, copy_id: str) -> None:
        self.selected_id = copy_id
        self.preview = None
        self.query_one("#copy-jobs-apply", Button).disabled = True
        self.query_one("#copy-jobs-details", Static).update("Loading copy details...")
        self._read_preview(copy_id)

    @work(thread=True, exclusive=True, group="copy-jobs-preview", exit_on_error=False)
    def _read_preview(self, copy_id: str) -> None:
        worker = get_current_worker()
        try:
            registry = CloneRegistry(self.registry_path)
            try:
                preview = _preview(registry, copy_id)
            finally:
                registry.close()
        except (CloneError, sqlite3.Error, OSError) as exc:
            if not worker.is_cancelled:
                self.app.call_from_thread(self._error, str(exc))
            return
        if not worker.is_cancelled:
            self.app.call_from_thread(self._show_preview, preview)

    def _show_preview(self, preview: CopyPreview) -> None:
        if self.selected_id != preview.id or self.running:
            return
        self.preview = preview
        self.query_one("#copy-jobs-details", Static).update(Text(preview.description))
        self.query_one("#copy-jobs-apply", Button).disabled = preview.status != "pending" or preview.cancelled

    @on(Button.Pressed, "#copy-jobs-apply")
    def apply(self) -> None:
        preview = self.preview
        if self.running or preview is None or preview.status != "pending" or preview.cancelled:
            return

        def confirmed(accept: bool) -> None:
            if accept:
                self.running = True
                for selector in ("#copy-jobs-list", "#copy-jobs-apply", "#copy-jobs-refresh", "#copy-jobs-back"):
                    self.query_one(selector).disabled = True
                self._status("Preparing copy...")
                self._apply(preview)

        self.app.push_screen(ConfirmCopyResumeScreen(preview), confirmed)

    @work(thread=True, exclusive=True, group="copy-job-apply", exit_on_error=False)
    def _apply(self, preview: CopyPreview) -> None:
        worker = get_current_worker()

        def progress(message: str) -> None:
            if worker.is_cancelled:
                raise CopyCancelled()
            self.app.call_from_thread(self._status, message)

        try:
            registry = CloneRegistry(self.registry_path)
            try:
                with clone_queue.job_lock(registry):
                    if _preview(registry, preview.id) != preview:
                        raise CloneError("Copy or mappings changed since preview; refresh and review again.")
                    clone_copy.finish_copy(registry, preview.id, progress=progress, expected_members=preview.members)
                result = "Copy complete; review pending propagation under Jobs."
            finally:
                registry.close()
        except CopyCancelled:
            return
        except (CloneError, sqlite3.Error, OSError) as exc:
            result = f"Could not complete copy: {exc}"
        if not worker.is_cancelled:
            self.app.call_from_thread(self._finished, result)

    def _status(self, message: str) -> None:
        self.query_one("#copy-jobs-status", Static).update(Text(message))

    def _finished(self, message: str) -> None:
        self.running = False
        for selector in ("#copy-jobs-list", "#copy-jobs-refresh", "#copy-jobs-back"):
            self.query_one(selector).disabled = False
        self._status(message)
        self.load_jobs()

    def _error(self, message: str) -> None:
        self.preview = None
        self.query_one("#copy-jobs-apply", Button).disabled = True
        self.query_one("#copy-jobs-details", Static).update(Text(f"Cannot load copy: {message}"))

    @on(Button.Pressed, "#copy-jobs-refresh")
    def refresh_jobs(self) -> None:
        if not self.running:
            self.load_jobs()

    @on(Button.Pressed, "#copy-jobs-back")
    def action_back(self) -> None:
        if not self.running:
            self.dismiss(None)
