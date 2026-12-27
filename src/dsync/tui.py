"""Clone-set dashboard and read-only two-pane filesystem browser."""

import os
import sqlite3
import time
from pathlib import Path

from rich.text import Text
from textual import on, work
from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen, Screen
from textual.widgets import Button, Footer, Header, Input, OptionList, Static
from textual.widgets.option_list import Option
from textual.worker import get_current_worker

from . import clone_queue
from .clone_compare import _member_path, compare_set
from .clones import CloneError, CloneRegistry
from .inventory import InventoryError


class DirectoryPane(Vertical):
    PAGE_SIZE = 250

    def __init__(self, title: str, initial: Path):
        super().__init__(classes="directory-pane")
        self.title = title
        self.initial = initial
        self.current: Path | None = None
        self.entries: list[tuple[str, bool, bool]] = []
        self.page = 0

    def compose(self) -> ComposeResult:
        yield Static(self.title, classes="pane-title")
        yield Input(str(self.initial), placeholder="Directory path", classes="directory-path")
        with Horizontal(classes="pane-controls"):
            yield Button("Open", classes="open", compact=True)
            yield Button("Up", classes="up", compact=True)
            yield Button("Previous", classes="previous", compact=True)
            yield Button("Next", classes="next", compact=True)
        yield Static("Loading...", classes="directory-status")
        yield OptionList(classes="directory-entries", markup=False)

    def on_mount(self) -> None:
        self.load_directory(self.initial)

    def load_directory(self, path: Path) -> None:
        self.query_one(".directory-status", Static).update(f"Loading {path}...")
        self._scan(path)

    @work(thread=True, exclusive=True, group="directory", exit_on_error=False)
    def _scan(self, path: Path) -> None:
        worker = get_current_worker()
        try:
            path = path.expanduser().resolve(strict=True)
            entries = []
            with os.scandir(path) as iterator:
                for entry in iterator:
                    if worker.is_cancelled:
                        return
                    is_link = entry.is_symlink()
                    entries.append((entry.name, entry.is_dir(follow_symlinks=False), is_link))
            entries.sort(key=lambda item: (not item[1], item[0].casefold(), item[0]))
        except OSError as exc:
            if not worker.is_cancelled:
                self.app.call_from_thread(self._show_error, str(exc))
            return
        if not worker.is_cancelled:
            self.app.call_from_thread(self._show_directory, path, entries)

    def _show_error(self, message: str) -> None:
        if self.current is not None:
            self.query_one(Input).value = str(self.current)
        self.query_one(".directory-status", Static).update(Text(f"Cannot open directory: {message}"))

    def _show_directory(self, path: Path, entries: list[tuple[str, bool, bool]]) -> None:
        self.current, self.entries, self.page = path, entries, 0
        self.query_one(Input).value = str(path)
        self._show_page()

    def _show_page(self) -> None:
        options = self.query_one(OptionList)
        options.clear_options()
        start = self.page * self.PAGE_SIZE
        visible = self.entries[start:start + self.PAGE_SIZE]
        options.add_options([
            Option(Text(f"{'[D]' if directory else '[L]' if link else '[F]'} {name}"), id=str(start + index))
            for index, (name, directory, link) in enumerate(visible)
        ])
        total = len(self.entries)
        end = min(start + len(visible), total)
        self.query_one(".directory-status", Static).update(
            f"{start + 1 if total else 0:,}-{end:,} of {total:,} entries. Read-only."
        )
        self.query_one(".previous", Button).disabled = self.page == 0
        self.query_one(".next", Button).disabled = end >= total

    @on(Input.Submitted)
    def submitted(self, event: Input.Submitted) -> None:
        self.load_directory(Path(event.value))

    @on(Button.Pressed, ".open")
    def open_path(self) -> None:
        self.load_directory(Path(self.query_one(Input).value))

    @on(Button.Pressed, ".up")
    def up(self) -> None:
        if self.current is not None:
            self.load_directory(self.current.parent)

    @on(Button.Pressed, ".previous")
    def previous(self) -> None:
        if self.page:
            self.page -= 1
            self._show_page()

    @on(Button.Pressed, ".next")
    def next(self) -> None:
        if (self.page + 1) * self.PAGE_SIZE < len(self.entries):
            self.page += 1
            self._show_page()

    @on(OptionList.OptionSelected)
    def select_entry(self, event: OptionList.OptionSelected) -> None:
        if self.current is None or event.option.id is None:
            return
        name, directory, link = self.entries[int(event.option.id)]
        if directory and not link:
            self.load_directory(self.current / name)
        else:
            self.query_one(".directory-status", Static).update(
                Text(f"Selected: {self.current / name} (read-only)")
            )


class BrowserScreen(Screen):
    BINDINGS = [("escape", "app.pop_screen", "Dashboard")]

    def __init__(self, left: Path, right: Path):
        super().__init__()
        self.left = left
        self.right = right

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static("File browser (read-only). Select a directory to open it.", id="browser-title")
        with Horizontal(id="browser-panes"):
            yield DirectoryPane("Left", self.left)
            yield DirectoryPane("Right", self.right)
        yield Footer()


class CreateSetScreen(ModalScreen[str | None]):
    BINDINGS = [("escape", "cancel", "Cancel")]

    def __init__(self, registry_path: Path):
        super().__init__()
        self.registry_path = registry_path

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Static("Create clone set")
            yield Input(placeholder="Clone set name", id="set-name")
            yield Static("", classes="dialog-error")
            with Horizontal(classes="dialog-actions"):
                yield Button("Create", id="confirm-create")
                yield Button("Cancel", id="cancel-create")

    @on(Input.Submitted)
    @on(Button.Pressed, "#confirm-create")
    def create(self) -> None:
        name = self.query_one("#set-name", Input).value
        try:
            registry = CloneRegistry(self.registry_path)
            try:
                registry.create(name)
            finally:
                registry.close()
        except (CloneError, sqlite3.Error, OSError) as exc:
            self.query_one(".dialog-error", Static).update(Text(str(exc)))
            return
        self.dismiss(name.strip())

    @on(Button.Pressed, "#cancel-create")
    def action_cancel(self) -> None:
        self.dismiss(None)


class AddMemberScreen(ModalScreen[bool]):
    BINDINGS = [("escape", "cancel", "Cancel")]

    def __init__(self, registry_path: Path, name: str):
        super().__init__()
        self.registry_path = registry_path
        self.set_name = name

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Static(Text(f"Add member to {self.set_name}"))
            yield Static("Registered root:")
            yield Input(placeholder="/mnt/e/archive", id="member-root")
            yield Static("Directory inside root:")
            yield Input(placeholder="/mnt/e/archive/photos", id="member-directory")
            yield Static("", classes="dialog-error")
            with Horizontal(classes="dialog-actions"):
                yield Button("Add", id="confirm-member")
                yield Button("Cancel", id="cancel-member")

    @on(Input.Submitted, "#member-directory")
    @on(Button.Pressed, "#confirm-member")
    def add(self) -> None:
        root = self.query_one("#member-root", Input).value
        directory = self.query_one("#member-directory", Input).value
        if not root or not directory:
            self.query_one(".dialog-error", Static).update("Both paths are required.")
            return
        try:
            registry = CloneRegistry(self.registry_path)
            try:
                registry.add_member(self.set_name, Path(root), Path(directory))
            finally:
                registry.close()
        except (CloneError, InventoryError, sqlite3.Error, OSError) as exc:
            self.query_one(".dialog-error", Static).update(Text(str(exc)))
            return
        self.dismiss(True)

    @on(Button.Pressed, "#cancel-member")
    def action_cancel(self) -> None:
        self.dismiss(False)


class ScanCancelled(Exception):
    pass


class DsyncApp(App):
    TITLE = "dsync"
    BINDINGS = [("q", "quit", "Quit"), ("r", "refresh_dashboard", "Refresh")]
    CSS = """
    #dashboard { height: 1fr; }
    #sets-column { width: 35%; border: solid $primary; padding: 0 1; }
    #details-column { width: 65%; border: solid $primary; padding: 0 1; }
    #sets { height: 1fr; }
    #details { height: 1fr; overflow-y: auto; }
    #scan-status { height: auto; max-height: 8; overflow-y: auto; }
    #actions { height: auto; }
    #actions Button { min-width: 1; margin-right: 1; }
    #browser-title, .pane-title { height: 1; text-style: bold; }
    #browser-panes { height: 1fr; }
    .directory-pane { width: 1fr; border: solid $primary; padding: 0 1; }
    .directory-path { height: 3; }
    .pane-controls { height: auto; }
    .pane-controls Button { min-width: 1; margin-right: 1; }
    .directory-status { height: 2; }
    .directory-entries { height: 1fr; }
    CreateSetScreen, AddMemberScreen { align: center middle; }
    .dialog { width: 80; max-width: 90%; height: auto; background: $surface;
              border: solid $primary; padding: 1 2; }
    .dialog-error { height: auto; min-height: 1; color: $error; }
    .dialog-actions { height: auto; }
    .dialog-actions Button { margin-right: 1; }
    """

    def __init__(self, registry_path: Path):
        super().__init__()
        self.registry_path = registry_path
        self.set_names: list[str] = []
        self.selected_name: str | None = None
        self.browse_root = Path.home()
        self.comparing = False

    def compose(self) -> ComposeResult:
        yield Header()
        with Horizontal(id="dashboard"):
            with Vertical(id="sets-column"):
                yield Static("Clone sets", classes="pane-title")
                yield OptionList(id="sets", markup=False)
            with Vertical(id="details-column"):
                yield Static("Members and queued work", classes="pane-title")
                yield Static("", id="details")
                yield Static("", id="scan-status")
                with Horizontal(id="actions"):
                    yield Button("New set", id="new-set", compact=True)
                    yield Button("Add member", id="add-member", compact=True)
                    yield Button("Compare", id="compare", compact=True)
                    yield Button("Browse", id="browse", compact=True)
        yield Footer()

    def on_mount(self) -> None:
        self.action_refresh_dashboard()

    def action_refresh_dashboard(self) -> None:
        if self.comparing:
            return
        try:
            registry = CloneRegistry(self.registry_path)
        except (sqlite3.Error, OSError) as exc:
            self.query_one("#details", Static).update(Text(f"Cannot open clone registry: {exc}"))
            self.query_one("#compare", Button).disabled = True
            self.query_one("#add-member", Button).disabled = True
            return
        try:
            self.set_names = [row["name"] for row in registry.sets()]
            options = self.query_one("#sets", OptionList)
            options.clear_options()
            options.add_options([Option(Text(name)) for name in self.set_names])
            if self.set_names:
                index = self.set_names.index(self.selected_name) if self.selected_name in self.set_names else 0
                options.highlighted = index
                self._show_set(registry, self.set_names[index])
            else:
                self.selected_name = None
                self.query_one("#details", Static).update(
                    "No clone sets yet. Create one with `dsync clones create NAME`."
                )
                self.query_one("#compare", Button).disabled = True
                self.query_one("#add-member", Button).disabled = True
        except (CloneError, sqlite3.Error, OSError) as exc:
            self.query_one("#details", Static).update(Text(f"Cannot load clone sets: {exc}"))
            self.query_one("#compare", Button).disabled = True
            self.query_one("#add-member", Button).disabled = True
        finally:
            registry.close()

    def _show_set(self, registry: CloneRegistry, name: str) -> None:
        self.selected_name = name
        members = registry.members(name)
        details = Text(f"{name}\n\n")
        self.browse_root = Path.home()
        found_root = False
        for number, member in enumerate(members, 1):
            try:
                root = _member_path(member)
                state = str(root)
                if not found_root:
                    self.browse_root = root
                    found_root = True
            except CloneError as exc:
                state = f"Unavailable: {exc}"
            details.append(f"{number}. {member['drive_name']} [{member['drive_id'][:8]}]\n   {state}\n")
        if not members:
            details.append("No members configured.\n")
        pending = [job for job in clone_queue.jobs(registry) if job["name"] == name and job["pending"]]
        details.append(f"\n{len(pending):,} propagation job(s) pending.")
        self.query_one("#details", Static).update(details)
        self.query_one("#add-member", Button).disabled = self.comparing
        self.query_one("#compare", Button).disabled = self.comparing or len(members) < 2

    @on(OptionList.OptionHighlighted, "#sets")
    def selected_set(self, event: OptionList.OptionHighlighted) -> None:
        if event.option_index >= len(self.set_names):
            return
        try:
            registry = CloneRegistry(self.registry_path)
        except (sqlite3.Error, OSError) as exc:
            self.query_one("#details", Static).update(Text(f"Cannot open clone registry: {exc}"))
            self.query_one("#compare", Button).disabled = True
            self.query_one("#add-member", Button).disabled = True
            return
        try:
            self._show_set(registry, self.set_names[event.option_index])
        except (CloneError, sqlite3.Error, OSError) as exc:
            self.query_one("#details", Static).update(Text(f"Cannot load clone set: {exc}"))
            self.query_one("#compare", Button).disabled = True
            self.query_one("#add-member", Button).disabled = True
        finally:
            registry.close()

    @on(Button.Pressed, "#browse")
    def browse(self) -> None:
        self.push_screen(BrowserScreen(Path.home(), self.browse_root))

    @on(Button.Pressed, "#new-set")
    def create_set(self) -> None:
        def created(name: str | None) -> None:
            if name is not None:
                self.selected_name = name
                self.action_refresh_dashboard()

        self.push_screen(CreateSetScreen(self.registry_path), created)

    @on(Button.Pressed, "#add-member")
    def add_member(self) -> None:
        if self.selected_name is not None:
            self.push_screen(AddMemberScreen(self.registry_path, self.selected_name),
                             lambda added: self.action_refresh_dashboard() if added else None)

    @on(Button.Pressed, "#compare")
    def compare(self) -> None:
        if self.selected_name is not None:
            self.comparing = True
            self.query_one("#compare", Button).disabled = True
            self.query_one("#browse", Button).disabled = True
            self.query_one("#new-set", Button).disabled = True
            self.query_one("#add-member", Button).disabled = True
            self.query_one("#sets", OptionList).disabled = True
            self.query_one("#scan-status", Static).update(f"Scanning {self.selected_name}...")
            self._compare(self.selected_name)

    @work(thread=True, exclusive=True, group="comparison", exit_on_error=False)
    def _compare(self, name: str) -> None:
        worker = get_current_worker()
        last_report = 0.0
        try:
            registry = CloneRegistry(self.registry_path)
        except (sqlite3.Error, OSError) as exc:
            if not worker.is_cancelled:
                self.call_from_thread(self._scan_finished, f"Cannot open clone registry: {exc}")
            return

        def report(label: str, checked: int, hashed: int, reused: int) -> None:
            nonlocal last_report
            if worker.is_cancelled:
                raise ScanCancelled()
            now = time.monotonic()
            if now - last_report >= 1:
                self.call_from_thread(
                    self._scan_message,
                    f"Scanning {name}: {label}\n{checked:,} files checked ({hashed:,} hashed, {reused:,} cached).",
                )
                last_report = now

        try:
            comparison = compare_set(registry, name, progress=report)
            count = 0
            examples = []
            for row in comparison.differences():
                if worker.is_cancelled:
                    raise ScanCancelled()
                count += 1
                if len(examples) < 5:
                    examples.append(row["path"])
            message = f"{name}: {count:,} differing path(s)." if count else f"{name}: no differences found."
            if examples:
                message += "\n" + "\n".join(examples)
                if count > len(examples):
                    message += "\nUse `dsync clones compare NAME --paths` for all differences."
        except ScanCancelled:
            return
        except (CloneError, sqlite3.Error, OSError) as exc:
            message = f"Comparison failed for {name}: {exc}"
        finally:
            registry.close()
        if not worker.is_cancelled:
            self.call_from_thread(self._scan_finished, message)

    def _scan_message(self, message: str) -> None:
        self.query_one("#scan-status", Static).update(Text(message))

    def _scan_finished(self, message: str) -> None:
        self._scan_message(message)
        self.comparing = False
        self.query_one("#browse", Button).disabled = False
        self.query_one("#new-set", Button).disabled = False
        self.query_one("#sets", OptionList).disabled = False
        self.action_refresh_dashboard()
