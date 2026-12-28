"""Browse directories when selecting clone-set paths."""

import os
import stat
from pathlib import Path

from rich.text import Text
from textual import on, work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Input, OptionList, Static
from textual.widgets.option_list import Option
from textual.worker import get_current_worker

from .inventory import InventoryError, marker


class DirectoryPicker(ModalScreen[Path | None]):
    BINDINGS = [("escape", "cancel", "Cancel")]
    PAGE_SIZE = 250
    DEFAULT_CSS = """
    DirectoryPicker { align: center middle; }
    DirectoryPicker #picker-dialog {
        width: 90%; max-width: 100; height: 90%; max-height: 34;
        background: $surface; border: solid $primary; padding: 1 2;
    }
    DirectoryPicker #picker-path-row, DirectoryPicker #picker-controls,
    DirectoryPicker #picker-actions { height: auto; }
    DirectoryPicker #picker-path { width: 1fr; }
    DirectoryPicker Button { min-width: 1; margin-right: 1; }
    DirectoryPicker #picker-list { height: 1fr; }
    DirectoryPicker #picker-status { height: auto; max-height: 4; overflow-y: auto; }
    """

    def __init__(self, initial: Path, *, boundary: Path | None = None, registered_root: bool = False):
        super().__init__()
        self.initial, self.boundary, self.registered_root = initial, boundary, registered_root
        self.current: Path | None = None
        self.current_identity: tuple[int, int] | None = None
        self.selected_marker_id: str | None = None
        self.entries: list[str] = []
        self.page = 0
        self.loading = False

    def compose(self) -> ComposeResult:
        title = "Choose a registered root" if self.registered_root else "Choose a directory"
        with Vertical(id="picker-dialog"):
            yield Static(title)
            with Horizontal(id="picker-path-row"):
                yield Input(str(self.initial), id="picker-path")
                yield Button("Open", id="picker-open", compact=True)
            with Horizontal(id="picker-controls"):
                yield Button("Up", id="picker-up", compact=True, disabled=True)
                yield Button("Previous", id="picker-previous", compact=True, disabled=True)
                yield Button("Next", id="picker-next", compact=True, disabled=True)
            yield Static("Loading directories...", id="picker-status")
            yield OptionList(id="picker-list", markup=False)
            with Horizontal(id="picker-actions"):
                yield Button("Select current", id="picker-select", compact=True, disabled=True)
                yield Button("Cancel", id="picker-cancel", compact=True)

    def on_mount(self) -> None:
        self.load_directory(self.initial)

    def load_directory(self, path: Path) -> None:
        self.loading = True
        self.query_one("#picker-select", Button).disabled = True
        self.query_one("#picker-status", Static).update(Text(f"Loading {path}..."))
        self._scan(path)

    @work(thread=True, exclusive=True, group="directory-picker", exit_on_error=False)
    def _scan(self, path: Path) -> None:
        worker = get_current_worker()
        try:
            path = path.expanduser().resolve(strict=True)
            if self.boundary is not None and not path.is_relative_to(self.boundary):
                raise ValueError(f"Choose a directory inside {self.boundary}.")
            before = path.stat(follow_symlinks=False)
            if not stat.S_ISDIR(before.st_mode):
                raise ValueError("The directory changed while browsing; open it again.")
            with os.scandir(path) as iterator:
                entries = []
                for entry in iterator:
                    if worker.is_cancelled:
                        return
                    if entry.name.casefold() != ".dsync" and entry.is_dir(follow_symlinks=False):
                        entries.append(entry.name)
            entries.sort(key=lambda name: (name.casefold(), name))
            after = path.stat(follow_symlinks=False)
            if (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino):
                raise ValueError("The directory changed while browsing; open it again.")
        except (OSError, ValueError, RuntimeError) as exc:
            if not worker.is_cancelled:
                self.app.call_from_thread(self._error, str(exc))
            return
        if not worker.is_cancelled:
            self.app.call_from_thread(self._show_directory, path, entries, (before.st_dev, before.st_ino))

    def _error(self, message: str) -> None:
        self.loading = False
        self.query_one("#picker-select", Button).disabled = True
        self.query_one("#picker-status", Static).update(Text(f"Cannot open directory: {message}"))

    def _show_directory(self, path: Path, entries: list[str], identity: tuple[int, int]) -> None:
        self.loading = False
        self.current, self.entries, self.page = path, entries, 0
        self.current_identity = identity
        self.query_one("#picker-path", Input).value = str(path)
        self._show_page()

    def _show_page(self) -> None:
        assert self.current is not None
        options = self.query_one("#picker-list", OptionList)
        options.clear_options()
        start = self.page * self.PAGE_SIZE
        visible = self.entries[start:start + self.PAGE_SIZE]
        options.add_options([Option(Text(name), id=str(start + index)) for index, name in enumerate(visible)])
        if visible:
            options.highlighted = 0
        end = min(start + len(visible), len(self.entries))
        self.query_one("#picker-status", Static).update(
            Text(f"{self.current}\n{start + 1 if self.entries else 0:,}-{end:,} of {len(self.entries):,} directories.")
        )
        self.query_one("#picker-up", Button).disabled = self.current == (self.boundary or self.current.parent)
        self.query_one("#picker-previous", Button).disabled = self.page == 0
        self.query_one("#picker-next", Button).disabled = end >= len(self.entries)
        self.query_one("#picker-select", Button).disabled = (
            self.loading or self.query_one("#picker-path", Input).value != str(self.current)
        )

    @on(Input.Changed, "#picker-path")
    def path_changed(self, event: Input.Changed) -> None:
        self.query_one("#picker-select", Button).disabled = (
            self.loading or self.current is None or event.value != str(self.current)
        )

    @on(Input.Submitted, "#picker-path")
    @on(Button.Pressed, "#picker-open")
    def open_path(self) -> None:
        self.load_directory(Path(self.query_one("#picker-path", Input).value))

    @on(Button.Pressed, "#picker-up")
    def up(self) -> None:
        if self.current is not None and self.current != self.boundary and self.current != self.current.parent:
            self.load_directory(self.current.parent)

    @on(Button.Pressed, "#picker-previous")
    def previous(self) -> None:
        if self.page:
            self.page -= 1
            self._show_page()

    @on(Button.Pressed, "#picker-next")
    def next(self) -> None:
        if (self.page + 1) * self.PAGE_SIZE < len(self.entries):
            self.page += 1
            self._show_page()

    @on(OptionList.OptionSelected, "#picker-list")
    def select_entry(self, event: OptionList.OptionSelected) -> None:
        if self.current is not None and event.option.id is not None:
            self.load_directory(self.current / self.entries[int(event.option.id)])

    @on(Button.Pressed, "#picker-select")
    def select_current(self) -> None:
        if self.loading or self.current is None or self.query_one("#picker-path", Input).value != str(self.current):
            return
        try:
            current = self.current.resolve(strict=True)
            if current != self.current or not current.is_dir():
                raise ValueError("The selected directory changed; open it again.")
            info = current.stat(follow_symlinks=False)
            if (info.st_dev, info.st_ino) != self.current_identity:
                raise ValueError("The selected directory changed; open it again.")
            if self.boundary is not None and not current.is_relative_to(self.boundary):
                raise ValueError(f"Choose a directory inside {self.boundary}.")
            if self.registered_root:
                self.selected_marker_id = marker(current)["id"]
                final = current.stat(follow_symlinks=False)
                if (final.st_dev, final.st_ino) != self.current_identity:
                    raise ValueError("The selected directory changed; open it again.")
        except (InventoryError, OSError, ValueError, RuntimeError) as exc:
            self.query_one("#picker-status", Static).update(Text(f"Cannot select directory: {exc}"))
            return
        self.dismiss(current)

    @on(Button.Pressed, "#picker-cancel")
    def action_cancel(self) -> None:
        self.dismiss(None)
