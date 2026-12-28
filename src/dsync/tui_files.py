"""Safe, confirmed directory creation for the file browser."""

import ctypes
import errno
import os
import sqlite3
import stat
import sys
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Callable

from rich.text import Text
from textual import on, work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Static
from textual.worker import get_current_worker

from . import clone_copy, clone_queue
from .clones import CloneError, CloneRegistry
from .inventory import InventoryError, marker


@dataclass(frozen=True)
class DirectoryAnchor:
    root: Path
    device: int
    inode: int


@dataclass(frozen=True)
class RenameAnchor:
    directory: DirectoryAnchor
    name: str
    device: int
    inode: int
    mode: int
    size: int
    mtime_ns: int
    ctime_ns: int


def directory_anchor(root: Path) -> DirectoryAnchor:
    if not root.is_absolute():
        raise CloneError("The browser directory must be an absolute path.")
    if any(part.casefold() == ".dsync" for part in root.parts):
        raise CloneError("Cannot create directories inside dsync metadata.")
    try:
        info = root.stat(follow_symlinks=False)
    except OSError as exc:
        raise CloneError(f"Cannot access directory {root}: {exc}") from exc
    if not stat.S_ISDIR(info.st_mode):
        raise CloneError(f"Not a directory or directory is a symlink: {root}")
    return DirectoryAnchor(root, info.st_dev, info.st_ino)


def directory_parts(value: str) -> tuple[str, ...]:
    parts = value.split("/")
    if ("\0" in value or any(not part or part in (".", "..") or part.casefold() == ".dsync" for part in parts)):
        raise CloneError("Enter a relative path without empty, '.', '..', or '.dsync' components.")
    return tuple(parts)


def create_directory(anchor: DirectoryAnchor, parts: tuple[str, ...],
                     check_cancel: Callable[[], None] | None = None) -> Path:
    """Create missing parents and a new final directory without following symlinks."""
    if not (hasattr(os, "O_NOFOLLOW") and hasattr(os, "O_DIRECTORY")
            and os.open in os.supports_dir_fd and os.mkdir in os.supports_dir_fd):
        raise CloneError("Directory creation requires safe directory-relative operations (Linux or WSL).")
    if directory_parts("/".join(parts)) != parts:
        raise CloneError("Invalid directory path.")
    created: list[str] = []
    fd = -1
    try:
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        fd = os.open(anchor.root, flags)
        info = os.fstat(fd)
        if (info.st_dev, info.st_ino) != (anchor.device, anchor.inode):
            raise CloneError("The browser directory changed since the preview.")
        for index, part in enumerate(parts):
            if check_cancel:
                check_cancel()
            try:
                os.mkdir(part, dir_fd=fd)
            except FileExistsError:
                if index == len(parts) - 1:
                    raise CloneError(f"Destination already exists; nothing was overwritten: {part}")
            else:
                created.append("/".join(parts[:index + 1]))
                os.fsync(fd)
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        os.fsync(fd)
        current = anchor.root.stat(follow_symlinks=False)
        if (current.st_dev, current.st_ino) != (anchor.device, anchor.inode):
            raise CloneError("The browser directory changed during creation; verify the result.")
        return anchor.root.joinpath(*parts)
    except (OSError, CloneError) as exc:
        detail = f" Already created: {', '.join(created)}." if created else " No directories were created."
        raise CloneError(f"Cannot create directory: {exc}.{detail}") from exc
    finally:
        if fd >= 0:
            os.close(fd)


def rename_anchor(root: Path, name: str) -> RenameAnchor:
    directory = directory_anchor(root)
    if len(directory_parts(name)) != 1:
        raise CloneError("Rename requires a single file or directory name.")
    try:
        info = (root / name).stat(follow_symlinks=False)
    except OSError as exc:
        raise CloneError(f"Cannot access {root / name}: {exc}") from exc
    if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
        raise CloneError("Only regular files and directories can be renamed; symlinks are not supported.")
    return RenameAnchor(directory, name, info.st_dev, info.st_ino, info.st_mode, info.st_size,
                        info.st_mtime_ns, info.st_ctime_ns)


def _intersects(left: Path, right: Path) -> bool:
    return left == right or left in right.parents or right in left.parents


def _check_local_rename(registry: CloneRegistry, source: Path, is_directory: bool) -> None:
    db_path = Path(registry.conn.execute("PRAGMA database_list").fetchone()["file"]).resolve()
    protected = [db_path, *(Path(str(db_path) + suffix) for suffix in ("-wal", "-shm", "-journal", ".jobs.lock"))]
    if any(source == path or (is_directory and source in path.parents) for path in protected):
        raise CloneError("Cannot rename the active dsync registry, its lock files, or their parent directories.")
    rows = registry.conn.execute(
        """SELECT m.drive_id, m.relative_path, p.root FROM members m
           LEFT JOIN mounts p ON p.drive_id=m.drive_id"""
    ).fetchall()
    if is_directory and any(row["root"] is None for row in rows):
        raise CloneError("Cannot safely rename a directory while clone members are unmapped.")
    for row in rows:
        if row["root"] is None:
            continue
        root = Path(row["root"])
        if is_directory:
            try:
                root_id = marker(root)["id"]
            except InventoryError as exc:
                raise CloneError("Cannot safely rename a directory while clone drives are unavailable.") from exc
            if root_id != row["drive_id"]:
                raise CloneError("Cannot safely rename a directory while clone drive mappings are stale.")
        member = root.joinpath(*PurePosixPath(row["relative_path"]).parts).resolve()
        if _intersects(source, member) or source == root or source in root.parents:
            raise CloneError("Renaming clone members or their parents is not supported yet.")
    known = {row["drive_id"] for row in rows}
    for root in (source, *source.parents) if is_directory else source.parents:
        marker_path = root / ".dsync" / "drive.json"
        try:
            marker_path.lstat()
        except (FileNotFoundError, NotADirectoryError):
            continue
        try:
            drive_id = marker(root)["id"]
        except InventoryError as exc:
            raise CloneError(f"Cannot verify a nearby drive marker: {exc}") from exc
        if drive_id in known:
            for row in rows:
                if row["drive_id"] == drive_id:
                    member = root.joinpath(*PurePosixPath(row["relative_path"]).parts)
                    if _intersects(source, member):
                        raise CloneError("Renaming clone members or their parents is not supported yet.")
    for row in registry.conn.execute("SELECT source_path FROM clone_copies WHERE status='pending'"):
        pending = Path(row["source_path"])
        if source == pending or (is_directory and source in pending.parents):
            raise CloneError("A pending copy references this path; complete or resolve it before renaming.")


def rename_local(registry_path: Path, anchor: RenameAnchor, new_name: str) -> Path:
    """Atomically rename a non-clone path without replacing an existing entry."""
    if len(directory_parts(new_name)) != 1:
        raise CloneError("Rename requires a single file or directory name.")
    if new_name == anchor.name:
        raise CloneError("The new name must differ from the current name.")
    if (sys.platform != "linux" or not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_DIRECTORY")
            or os.open not in os.supports_dir_fd or os.stat not in os.supports_dir_fd):
        raise CloneError("Safe renaming requires Linux or WSL.")
    libc = ctypes.CDLL(None, use_errno=True)
    renameat2 = getattr(libc, "renameat2", None)
    if renameat2 is None:
        raise CloneError("Safe no-replace renaming is unavailable on this system.")
    renameat2.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    renameat2.restype = ctypes.c_int
    source = anchor.directory.root / anchor.name
    renamed = False
    fd = -1
    try:
        registry = CloneRegistry(registry_path)
        try:
            with clone_queue.job_lock(registry):
                clone_copy._schema(registry)
                with registry.conn:
                    registry.conn.execute("BEGIN IMMEDIATE")
                    _check_local_rename(registry, source, stat.S_ISDIR(anchor.mode))
                    fd = os.open(anchor.directory.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                    root_info = os.fstat(fd)
                    if (root_info.st_dev, root_info.st_ino) != (anchor.directory.device, anchor.directory.inode):
                        raise CloneError("The browser directory changed since the preview.")
                    info = os.stat(anchor.name, dir_fd=fd, follow_symlinks=False)
                    current = (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
                    expected = (anchor.device, anchor.inode, anchor.mode, anchor.size, anchor.mtime_ns, anchor.ctime_ns)
                    if current != expected:
                        raise CloneError("The selected entry changed since the preview.")
                    if renameat2(fd, os.fsencode(anchor.name), fd, os.fsencode(new_name), 1) != 0:
                        number = ctypes.get_errno()
                        if number == errno.EEXIST:
                            raise CloneError(f"Destination already exists; nothing was overwritten: {new_name}")
                        raise OSError(number, os.strerror(number))
                    renamed = True
                    result = os.stat(new_name, dir_fd=fd, follow_symlinks=False)
                    if (result.st_dev, result.st_ino) != (anchor.device, anchor.inode):
                        raise CloneError("The renamed entry changed during the operation.")
                    os.fsync(fd)
                    current_root = anchor.directory.root.stat(follow_symlinks=False)
                    if (current_root.st_dev, current_root.st_ino) != (anchor.directory.device, anchor.directory.inode):
                        raise CloneError("The browser directory changed during the operation.")
        finally:
            registry.close()
        return anchor.directory.root / new_name
    except (OSError, sqlite3.Error, CloneError, RuntimeError) as exc:
        outcome = "The rename may have completed; check both names." if renamed else "No rename was performed."
        raise CloneError(f"Cannot rename: {exc} {outcome}") from exc
    finally:
        if fd >= 0:
            os.close(fd)


class DirectoryCreationCancelled(Exception):
    pass


class CreateDirectoryScreen(ModalScreen[Path | None]):
    BINDINGS = [("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    CreateDirectoryScreen { align: center middle; }
    CreateDirectoryScreen #directory-dialog {
        width: 90%; max-width: 90; height: auto; max-height: 90%;
        background: $surface; border: solid $primary; padding: 1 2;
    }
    CreateDirectoryScreen #directory-preview { height: auto; max-height: 8; overflow-y: auto; }
    CreateDirectoryScreen #directory-dialog-actions { height: auto; }
    CreateDirectoryScreen #directory-dialog-actions Button { min-width: 1; margin-right: 1; }
    """

    def __init__(self, anchor: DirectoryAnchor):
        super().__init__()
        self.anchor = anchor
        self.parts: tuple[str, ...] | None = None
        self.creating = False

    def compose(self) -> ComposeResult:
        with Vertical(id="directory-dialog"):
            yield Static(Text(f"Create a directory under: {self.anchor.root}"))
            yield Input(placeholder="Relative path, e.g. trip/new", id="new-directory-path")
            yield Static("Enter a relative path, then preview it.", id="directory-preview")
            with Horizontal(id="directory-dialog-actions"):
                yield Button("Preview", id="preview-directory", compact=True)
                yield Button("Create", id="confirm-directory", compact=True, disabled=True)
                yield Button("Cancel", id="cancel-directory", compact=True)

    @on(Input.Changed, "#new-directory-path")
    def input_changed(self) -> None:
        self.parts = None
        self.query_one("#confirm-directory", Button).disabled = True

    @on(Input.Submitted, "#new-directory-path")
    @on(Button.Pressed, "#preview-directory")
    def preview(self) -> None:
        try:
            self.parts = directory_parts(self.query_one("#new-directory-path", Input).value)
        except CloneError as exc:
            self.parts = None
            self.query_one("#confirm-directory", Button).disabled = True
            self.query_one("#directory-preview", Static).update(Text(str(exc)))
            return
        destination = self.anchor.root.joinpath(*self.parts)
        self.query_one("#directory-preview", Static).update(Text(
            f"Create: {destination}\n"
            "Missing parents will be created. Existing destinations are not replaced. "
            "Changes are local only and are not queued for clones. "
            "If interrupted, already created directories remain."
        ))
        self.query_one("#confirm-directory", Button).disabled = False

    @on(Button.Pressed, "#confirm-directory")
    def create(self) -> None:
        if self.parts is None or self.creating:
            return
        try:
            if directory_parts(self.query_one("#new-directory-path", Input).value) != self.parts:
                raise CloneError("The path changed since the preview; preview it again.")
        except CloneError as exc:
            self.parts = None
            self.query_one("#confirm-directory", Button).disabled = True
            self.query_one("#directory-preview", Static).update(Text(str(exc)))
            return
        self.creating = True
        for selector in ("#new-directory-path", "#preview-directory", "#confirm-directory", "#cancel-directory"):
            self.query_one(selector).disabled = True
        self.query_one("#directory-preview", Static).update("Creating directories...")
        self._create(self.parts)

    @work(thread=True, exclusive=True, group="create-directory", exit_on_error=False)
    def _create(self, parts: tuple[str, ...]) -> None:
        worker = get_current_worker()

        def check_cancel() -> None:
            if worker.is_cancelled:
                raise DirectoryCreationCancelled()

        try:
            path = create_directory(self.anchor, parts, check_cancel)
        except DirectoryCreationCancelled:
            return
        except CloneError as exc:
            if not worker.is_cancelled:
                self.app.call_from_thread(self._failed, str(exc))
            return
        if not worker.is_cancelled:
            self.app.call_from_thread(self.dismiss, path)

    def _failed(self, message: str) -> None:
        self.creating = False
        self.parts = None
        for selector in ("#new-directory-path", "#preview-directory", "#cancel-directory"):
            self.query_one(selector).disabled = False
        self.query_one("#directory-preview", Static).update(Text(message))

    @on(Button.Pressed, "#cancel-directory")
    def action_cancel(self) -> None:
        if not self.creating:
            self.dismiss(None)


class RenameScreen(ModalScreen[Path | None]):
    BINDINGS = [("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    RenameScreen { align: center middle; }
    RenameScreen #rename-dialog {
        width: 90%; max-width: 90; height: auto; max-height: 90%;
        background: $surface; border: solid $primary; padding: 1 2;
    }
    RenameScreen #rename-preview { height: auto; max-height: 8; overflow-y: auto; }
    RenameScreen #rename-actions { height: auto; }
    RenameScreen #rename-actions Button { min-width: 1; margin-right: 1; }
    """

    def __init__(self, registry_path: Path, anchor: RenameAnchor):
        super().__init__()
        self.registry_path = registry_path
        self.anchor = anchor
        self.new_name: str | None = None
        self.renaming = False

    def compose(self) -> ComposeResult:
        with Vertical(id="rename-dialog"):
            yield Static(Text(f"Rename: {self.anchor.directory.root / self.anchor.name}"))
            yield Input(value=self.anchor.name, placeholder="New name", id="rename-name")
            yield Static("Enter a new name, then preview it.", id="rename-preview")
            with Horizontal(id="rename-actions"):
                yield Button("Preview", id="preview-rename", compact=True)
                yield Button("Rename", id="confirm-rename", compact=True, disabled=True)
                yield Button("Cancel", id="cancel-rename", compact=True)

    @on(Input.Changed, "#rename-name")
    def input_changed(self) -> None:
        self.new_name = None
        self.query_one("#confirm-rename", Button).disabled = True

    @on(Input.Submitted, "#rename-name")
    @on(Button.Pressed, "#preview-rename")
    def preview(self) -> None:
        name = self.query_one("#rename-name", Input).value
        try:
            if len(directory_parts(name)) != 1 or name == self.anchor.name:
                raise CloneError("Enter one new name different from the current name.")
        except CloneError as exc:
            self.new_name = None
            self.query_one("#confirm-rename", Button).disabled = True
            self.query_one("#rename-preview", Static).update(Text(str(exc)))
            return
        self.new_name = name
        self.query_one("#rename-preview", Static).update(Text(
            f"From: {self.anchor.directory.root / self.anchor.name}\n"
            f"To: {self.anchor.directory.root / name}\n"
            "This is a local rename only. Clone members and paths referenced by pending copies "
            "are blocked. Existing destinations will not be overwritten."
        ))
        self.query_one("#confirm-rename", Button).disabled = False

    @on(Button.Pressed, "#confirm-rename")
    def rename(self) -> None:
        if self.new_name is None or self.renaming:
            return
        if self.query_one("#rename-name", Input).value != self.new_name:
            self.new_name = None
            self.query_one("#confirm-rename", Button).disabled = True
            self.query_one("#rename-preview", Static).update("The name changed; preview it again.")
            return
        self.renaming = True
        for selector in ("#rename-name", "#preview-rename", "#confirm-rename", "#cancel-rename"):
            self.query_one(selector).disabled = True
        self.query_one("#rename-preview", Static).update("Renaming...")
        self._rename(self.new_name)

    @work(thread=True, exclusive=True, group="rename-local", exit_on_error=False)
    def _rename(self, new_name: str) -> None:
        worker = get_current_worker()
        if worker.is_cancelled:
            return
        try:
            path = rename_local(self.registry_path, self.anchor, new_name)
        except (CloneError, OSError, sqlite3.Error) as exc:
            if not worker.is_cancelled:
                self.app.call_from_thread(self._failed, str(exc))
            return
        if not worker.is_cancelled:
            self.app.call_from_thread(self.dismiss, path)

    def _failed(self, message: str) -> None:
        self.renaming = False
        self.new_name = None
        for selector in ("#rename-name", "#preview-rename", "#cancel-rename"):
            self.query_one(selector).disabled = False
        self.query_one("#rename-preview", Static).update(Text(message))

    @on(Button.Pressed, "#cancel-rename")
    def action_cancel(self) -> None:
        if not self.renaming:
            self.dismiss(None)
