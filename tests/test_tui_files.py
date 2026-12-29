import asyncio
import errno
import os
import tempfile
import threading
from dataclasses import replace
from pathlib import Path

import pytest
from textual.widgets import Input, Static
from typer.testing import CliRunner

from dsync import clone_copy, clone_queue, clone_rename
from dsync.cli import app as cli_app
from dsync.clones import CloneError, CloneRegistry
from dsync.inventory import initialize
from dsync.tui import BrowserScreen, DirectoryPane, DirectoryPathSuggester, DsyncApp
from dsync.tui_bulk_local_delete import BulkLocalDeleteScreen, _validate_batch as _validate_delete_batch
from dsync.tui_bulk_clone_rename import BulkCloneRenameScreen
from dsync.tui_bulk_clone_copy import BulkCloneCopyScreen
from dsync.tui_bulk_clone_move import BulkCloneMoveScreen
from dsync.tui_bulk_clone_delete import BulkCloneDeleteScreen, _preview_all as _preview_delete_batch
from dsync.tui_bulk_local_rename import BulkLocalRenameScreen, _validate_batch as _validate_rename_batch
from dsync.tui_bulk_local_transfer import BulkLocalCopyScreen, BulkLocalMoveScreen, _validate_batch
from dsync.tui_clone_rename import CloneRenameScreen
from dsync.tui_clone_copy import CloneCopyScreen
from dsync.tui_clone_delete import CloneDeleteScreen, _delete_local
from dsync.tui_clone_move import CloneMoveScreen
from dsync.tui_clone_quarantine import (
    CloneQuarantineScreen, _rename_local_clone, original_name, quarantine_name,
)
from dsync.tui_clone_rename import _preview
from dsync.tui_files import create_directory, directory_anchor, directory_parts, rename_anchor, rename_local
from dsync.tui_local_copy import LocalCopyScreen, copy_local
from dsync.tui_local_delete import LocalDeleteScreen, delete_local
from dsync.tui_local_move import LocalMoveScreen, move_local


@pytest.mark.parametrize("value", ["", "/absolute", "a/../b", ".", "a//b", ".dsync/data", "a/.DSYNC/b", "a/"])
def test_directory_creation_rejects_unsafe_paths(value):
    with pytest.raises(CloneError, match="relative path"):
        directory_parts(value)


def test_directory_creation_reuses_existing_parents_but_never_replaces_destination(tmp_path):
    (tmp_path / "existing").mkdir()
    destination = tmp_path / "existing" / "new" / "leaf"
    anchor = directory_anchor(tmp_path)
    parts = directory_parts("existing/new/leaf")
    assert create_directory(anchor, parts) == destination
    assert destination.is_dir()
    marker = destination / "keep"
    marker.write_text("unchanged")
    with pytest.raises(CloneError, match="already exists"):
        create_directory(anchor, parts)
    assert marker.read_text() == "unchanged"


def test_directory_creation_rejects_symlink_and_changed_anchor(tmp_path):
    root = tmp_path / "root"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    (root / "link").symlink_to(outside, target_is_directory=True)
    anchor = directory_anchor(root)
    with pytest.raises(CloneError, match="Cannot create directory"):
        create_directory(anchor, directory_parts("link/new"))
    assert not (outside / "new").exists()
    root.rename(tmp_path / "old-root")
    root.mkdir()
    with pytest.raises(CloneError, match="changed since the preview"):
        create_directory(anchor, directory_parts("new"))
    assert not (root / "new").exists()


def test_directory_creation_reports_partially_created_parents(tmp_path, monkeypatch):
    anchor = directory_anchor(tmp_path)

    def fail_fsync(fd):
        raise OSError("simulated failure")

    monkeypatch.setattr("dsync.tui_files.os.fsync", fail_fsync)
    with pytest.raises(CloneError, match="Already created: parent"):
        create_directory(anchor, directory_parts("parent/child"))
    assert (tmp_path / "parent").is_dir()
    assert not (tmp_path / "parent" / "child").exists()


def test_directory_creation_rejects_metadata_as_anchor(tmp_path):
    metadata = tmp_path / ".dsync"
    metadata.mkdir()
    with pytest.raises(CloneError, match="metadata"):
        directory_anchor(metadata)


def test_directory_suggestions_handle_paths_and_refresh(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "repos").mkdir()
    (tmp_path / "reports").mkdir()
    (tmp_path / ".private").mkdir()
    (tmp_path / "readme").write_text("not a directory")
    (tmp_path / "alias").symlink_to(tmp_path / "repos", target_is_directory=True)
    suggest = DirectoryPathSuggester._suggest
    assert suggest("~/repo") == "~/reports/"
    assert suggest("~/repos") == "~/repos/"
    assert suggest("~/.p") == "~/.private/"
    assert suggest("~/read") is None
    assert suggest("~/a") == "~/alias/"
    assert suggest("~/missing/child") is None
    (tmp_path / "reports").rename(tmp_path / "archive")
    assert suggest("~/repo") == "~/repos/"


@pytest.mark.parametrize("pane_index", [0, 1])
def test_browser_directory_path_suggestion_acceptance(tmp_path, monkeypatch, pane_index):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "repos").mkdir()
    (tmp_path / "repos" / "projects").mkdir()

    async def exercise():
        app = DsyncApp(tmp_path / "state.sqlite3")
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.click("#browse")
            await app.workers.wait_for_complete()
            await pilot.pause()
            pane = list(app.screen.query(DirectoryPane))[pane_index]
            field = pane.query_one(".directory-path", Input)
            field.focus()
            field.value = f"{tmp_path}/re"
            field.cursor_position = len(field.value)
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert field._suggestion == f"{tmp_path}/repos/"
            await pilot.press("right")
            assert field.value == f"{tmp_path}/repos/"
            assert pane.current == tmp_path
            await pilot.press("tab")
            assert not field.has_focus
            field.focus()
            field.value += "pro"
            field.cursor_position = len(field.value)
            await app.workers.wait_for_complete()
            await pilot.pause()
            await pilot.press("right")
            assert field.value == f"{tmp_path}/repos/projects/"
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert pane.current == tmp_path / "repos" / "projects"

    asyncio.run(exercise())


def test_browser_directory_suggestion_reports_unreadable_parent(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))

    def refuse(value):
        raise PermissionError("directory access denied")

    async def exercise():
        app = DsyncApp(tmp_path / "state.sqlite3")
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.click("#browse")
            await app.workers.wait_for_complete()
            await pilot.pause()
            pane = list(app.screen.query(DirectoryPane))[0]
            monkeypatch.setattr(DirectoryPathSuggester, "_suggest", staticmethod(refuse))
            field = pane.query_one(".directory-path", Input)
            field.value = f"{tmp_path}/x"
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert "directory access denied" in str(pane.query_one(".directory-status", Static).content)
            assert field.value == f"{tmp_path}/x"

    asyncio.run(exercise())


def test_browser_previews_and_creates_directories_only_after_confirmation(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))

    async def exercise():
        app = DsyncApp(tmp_path / "state.sqlite3")
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.click("#browse")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert isinstance(app.screen, BrowserScreen)
            pane = list(app.screen.query(DirectoryPane))[0]
            await pilot.click(pane.query_one(".new-directory"))
            app.screen.query_one("#new-directory-path", Input).value = "parent/child"
            await pilot.click("#preview-directory")
            assert "not queued for clones" in str(app.screen.query_one("#directory-preview", Static).content)
            assert not (tmp_path / "parent").exists()
            await pilot.press("escape")
            assert not (tmp_path / "parent").exists()
            await pilot.pause(0.25)
            await pilot.click(pane.query_one(".new-directory"))
            field = app.screen.query_one("#new-directory-path", Input)
            field.value = "parent/child"
            await pilot.click("#preview-directory")
            field.value = "parent/changed"
            await pilot.pause()
            assert app.screen.query_one("#confirm-directory").disabled
            await pilot.pause(0.25)
            await pilot.click("#preview-directory")
            await pilot.click("#confirm-directory")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert (tmp_path / "parent" / "changed").is_dir()
            assert not (tmp_path / "parent" / "child").exists()

    asyncio.run(exercise())


@pytest.fixture
def browser_copy_environment(tmp_path, monkeypatch):
    source_dir = tmp_path / "incoming"
    source_dir.mkdir()
    (source_dir / "photo.jpg").write_bytes(b"photo data")
    monkeypatch.setenv("HOME", str(source_dir))
    registry_path = tmp_path / "state.sqlite3"
    registry = CloneRegistry(registry_path)
    registry.create("Photos")
    roots = [tmp_path / "a", tmp_path / "b"]
    for root in roots:
        root.mkdir()
        initialize(root, root.name)
        registry.add_member("Photos", root, root)
    registry.close()
    return registry_path, source_dir, roots


async def open_browser_copy(app, pilot):
    await pilot.click("#browse")
    await app.workers.wait_for_complete()
    await pilot.pause()
    pane = list(app.screen.query(DirectoryPane))[0]
    index = next(i for i, entry in enumerate(pane.entries) if entry[0] == "photo.jpg")
    pane.query_one(".directory-entries").highlighted = index
    await pilot.pause()
    await pilot.click(pane.query_one(".copy-to-other"))
    assert isinstance(app.screen, CloneCopyScreen)


def test_browser_copy_outside_directory_into_clone(browser_copy_environment):
    registry_path, source_dir, roots = browser_copy_environment
    (source_dir / "event").mkdir()
    (source_dir / "event" / "nested").mkdir()
    (source_dir / "event" / "photo.jpg").write_bytes(b"outside photo")
    (source_dir / "event" / "nested" / "raw.jpg").write_bytes(b"outside raw")

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.click("#browse")
            await app.workers.wait_for_complete()
            await pilot.pause()
            source_pane = list(app.screen.query(DirectoryPane))[0]
            index = next(i for i, entry in enumerate(source_pane.entries) if entry[0] == "event")
            source_pane.query_one(".directory-entries").highlighted = index
            await pilot.pause()
            await pilot.click(source_pane.query_one(".copy-to-other"))
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert isinstance(app.screen, CloneCopyScreen)
            assert "regular file" in str(app.screen.query_one("#clone-copy-details", Static).content)
            await pilot.click("#clone-copy-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert isinstance(app.screen, BrowserScreen)

    asyncio.run(exercise())
    registry = CloneRegistry(registry_path)
    try:
        assert (roots[0] / "event" / "photo.jpg").read_bytes() == b"outside photo"
        assert (roots[0] / "event" / "nested" / "raw.jpg").read_bytes() == b"outside raw"
        assert (source_dir / "event" / "photo.jpg").read_bytes() == b"outside photo"
        assert {job["path"] for job in clone_queue.jobs(registry) if job["kind"] == "file"} == {
            "event/photo.jpg",
            "event/nested/raw.jpg",
        }
    finally:
        registry.close()


def test_browser_copy_empty_directory_tree_into_clone(browser_copy_environment):
    registry_path, source_dir, roots = browser_copy_environment
    (source_dir / "empty-only" / "nested" / "leaf").mkdir(parents=True)

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.click("#browse")
            await app.workers.wait_for_complete()
            await pilot.pause()
            pane = list(app.screen.query(DirectoryPane))[0]
            pane.query_one(".directory-entries").highlighted = next(
                i for i, entry in enumerate(pane.entries) if entry[0] == "empty-only"
            )
            await pilot.pause()
            await pilot.click(pane.query_one(".copy-to-other"))
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert isinstance(app.screen, CloneCopyScreen)
            assert "0 regular file(s)" in str(app.screen.query_one("#clone-copy-details", Static).content)
            await pilot.click("#clone-copy-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert isinstance(app.screen, BrowserScreen)

    asyncio.run(exercise())
    registry = CloneRegistry(registry_path)
    try:
        assert (roots[0] / "empty-only" / "nested" / "leaf").is_dir()
        jobs = clone_queue.jobs(registry)
        assert {job["path"] for job in jobs} == {
            "empty-only", "empty-only/nested", "empty-only/nested/leaf"
        }
        assert all(job["kind"] == "directory" for job in jobs)
        for job in jobs:
            assert clone_queue.apply_job(registry, job["id"]) == 0
        assert (roots[1] / "empty-only" / "nested" / "leaf").is_dir()
        assert (source_dir / "empty-only" / "nested" / "leaf").is_dir()
    finally:
        registry.close()


@pytest.mark.parametrize("size", [(80, 24), (120, 40)])
def test_browser_copy_previews_and_queues_without_removing_source(browser_copy_environment, size):
    registry_path, source_dir, roots = browser_copy_environment

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=size) as pilot:
            await open_browser_copy(app, pilot)
            assert "original remains" in str(app.screen.query_one("#clone-copy-details", Static).content)
            assert not (roots[0] / "photo.jpg").exists()
            await pilot.press("escape")
            assert not (roots[0] / "photo.jpg").exists()
            await pilot.pause(0.25)
            pane = list(app.screen.query(DirectoryPane))[0]
            await pilot.click(pane.query_one(".copy-to-other"))
            await pilot.click("#clone-copy-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert (source_dir / "photo.jpg").read_bytes() == b"photo data"
            assert (roots[0] / "photo.jpg").read_bytes() == b"photo data"
            assert not (roots[1] / "photo.jpg").exists()

    asyncio.run(exercise())
    registry = CloneRegistry(registry_path)
    try:
        jobs = clone_queue.jobs(registry)
        assert len(jobs) == 1
        assert jobs[0]["pending"] == 1
    finally:
        registry.close()


def test_browser_copy_refuses_changed_preview(browser_copy_environment):
    registry_path, source_dir, roots = browser_copy_environment

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_browser_copy(app, pilot)
            (source_dir / "photo.jpg").write_bytes(b"changed")
            await pilot.click("#clone-copy-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert "changed" in str(app.screen.query_one("#clone-copy-status", Static).content)
            assert not (roots[0] / "photo.jpg").exists()

    asyncio.run(exercise())


@pytest.mark.parametrize("after_queue", [False, True])
def test_browser_copy_pause_keeps_recoverable_state(browser_copy_environment, monkeypatch, after_queue):
    registry_path, source, roots = browser_copy_environment
    finish = clone_copy.finish_copy
    entered, release = threading.Event(), threading.Event()

    def gated_finish(registry, copy_id, *args, **kwargs):
        progress = kwargs["progress"]

        def gated_progress(message):
            if not entered.is_set() and (not after_queue or message.startswith("Verified the copy")):
                entered.set()
                if not release.wait(10):
                    raise TimeoutError("Pause test timed out")
            progress(message)

        kwargs["progress"] = gated_progress
        return finish(registry, copy_id, *args, **kwargs)

    monkeypatch.setattr(clone_copy, "finish_copy", gated_finish)

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(80, 24)) as pilot:
            await open_browser_copy(app, pilot)
            await pilot.click("#clone-copy-confirm")
            try:
                assert await asyncio.to_thread(entered.wait, 5)
                await pilot.click("#clone-copy-pause")
            finally:
                release.set()
            await app.workers.wait_for_complete()
            await pilot.pause()
            status = str(app.screen.query_one("#clone-copy-status", Static).content)
            assert "Paused" in status and "Copies and Jobs" in status
            assert source.joinpath("photo.jpg").read_bytes() == b"photo data"
            assert not (roots[1] / "photo.jpg").exists()

    asyncio.run(exercise())
    registry = CloneRegistry(registry_path)
    try:
        copy = clone_copy.copies(registry)[0]
        assert copy["status"] == ("queued" if after_queue else "pending")
        if not after_queue:
            finish(registry, copy["id"])
        assert (roots[0] / "photo.jpg").read_bytes() == b"photo data"
        assert len(clone_queue.jobs(registry)) == 1
    finally:
        registry.close()


def test_bulk_clone_copy_outside_directories(browser_copy_environment):
    registry_path, source, roots = browser_copy_environment
    for name in ("event-a", "event-b"):
        (source / name).mkdir()
        (source / name / "photo.jpg").write_bytes(name.encode())

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.click("#browse")
            await app.workers.wait_for_complete()
            await pilot.pause()
            pane = list(app.screen.query(DirectoryPane))[0]
            for name in ("event-a", "event-b"):
                pane.query_one(".directory-entries").highlighted = next(
                    i for i, entry in enumerate(pane.entries) if entry[0] == name
                )
                await pilot.pause()
                await pilot.click(pane.query_one(".mark-entry"))
                await pilot.pause(0.25)
            await pilot.click(pane.query_one(".copy-marked-clones"))
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert isinstance(app.screen, BulkCloneCopyScreen)
            await pilot.click("#bulk-local-copy-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()

    asyncio.run(exercise())
    registry = CloneRegistry(registry_path)
    try:
        assert (roots[0] / "event-a" / "photo.jpg").read_bytes() == b"event-a"
        assert (roots[0] / "event-b" / "photo.jpg").read_bytes() == b"event-b"
        assert {job["path"] for job in clone_queue.jobs(registry) if job["kind"] == "file"} == {
            "event-a/photo.jpg",
            "event-b/photo.jpg",
        }
        assert (source / "event-a" / "photo.jpg").read_bytes() == b"event-a"
        assert (source / "event-b" / "photo.jpg").read_bytes() == b"event-b"
    finally:
        registry.close()


async def open_marked_clone_copy(app, pilot):
    await pilot.click("#browse")
    await app.workers.wait_for_complete()
    await pilot.pause()
    pane = list(app.screen.query(DirectoryPane))[0]
    for name in ("photo.jpg", "second.jpg"):
        pane.query_one(".directory-entries").highlighted = next(
            i for i, entry in enumerate(pane.entries) if entry[0] == name
        )
        await pilot.pause()
        await pilot.click(pane.query_one(".mark-entry"))
        await pilot.pause(0.25)
    assert set(pane.marked) == {"photo.jpg", "second.jpg"}
    await pilot.click(pane.query_one(".copy-marked-clones"))
    await app.workers.wait_for_complete()
    await pilot.pause()
    assert isinstance(app.screen, BulkCloneCopyScreen)
    return pane


@pytest.mark.parametrize("size", [(80, 24), (120, 40)])
def test_bulk_clone_copy_queues_each_file_for_separate_confirmation(browser_copy_environment, size):
    registry_path, source, roots = browser_copy_environment
    (source / "second.jpg").write_bytes(b"second")

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=size) as pilot:
            pane = await open_marked_clone_copy(app, pilot)
            details = str(app.screen.query_one("#bulk-local-copy-details", Static).content)
            assert "photo.jpg" in details and "second.jpg" in details and str(roots[1]) in details
            await pilot.press("escape")
            assert not (roots[0] / "photo.jpg").exists()
            await pilot.click(pane.query_one(".copy-marked-clones"))
            await app.workers.wait_for_complete()
            await pilot.pause()
            await pilot.click("#bulk-local-copy-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert (source / "photo.jpg").read_bytes() == (roots[0] / "photo.jpg").read_bytes() == b"photo data"
            assert (source / "second.jpg").read_bytes() == (roots[0] / "second.jpg").read_bytes() == b"second"
            assert not (roots[1] / "photo.jpg").exists() and not (roots[1] / "second.jpg").exists()

    asyncio.run(exercise())
    registry = CloneRegistry(registry_path)
    try:
        jobs = clone_queue.jobs(registry)
        assert len(jobs) == 2 and all(job["pending"] == 1 for job in jobs)
        for job in jobs:
            assert clone_queue.apply_job(registry, job["id"]) == 0
        assert (roots[1] / "photo.jpg").read_bytes() == b"photo data"
        assert (roots[1] / "second.jpg").read_bytes() == b"second"
    finally:
        registry.close()


def test_bulk_clone_copy_rechecks_all_files_before_copying(browser_copy_environment):
    registry_path, source, roots = browser_copy_environment
    (source / "second.jpg").write_bytes(b"second")

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_marked_clone_copy(app, pilot)
            (source / "second.jpg").write_bytes(b"changed")
            await pilot.click("#bulk-local-copy-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert "changed" in str(app.screen.query_one("#bulk-local-copy-status", Static).content)
            assert not (roots[0] / "photo.jpg").exists() and not (roots[0] / "second.jpg").exists()

    asyncio.run(exercise())


def test_bulk_clone_copy_reports_interrupted_copy_job(browser_copy_environment, monkeypatch):
    registry_path, source, roots = browser_copy_environment
    (source / "second.jpg").write_bytes(b"second")
    finish = clone_copy.finish_copy
    calls = 0

    def interrupt_second(registry, copy_id, *args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise CloneError("simulated interruption")
        return finish(registry, copy_id, *args, **kwargs)

    monkeypatch.setattr(clone_copy, "finish_copy", interrupt_second)

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_marked_clone_copy(app, pilot)
            await pilot.click("#bulk-local-copy-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            status = str(app.screen.query_one("#bulk-local-copy-status", Static).content)
            assert "Copied 1/2" in status and "journaled" in status and "Copies" in status
            assert (roots[0] / "photo.jpg").read_bytes() == b"photo data"
            assert not (roots[0] / "second.jpg").exists()
            assert not (roots[1] / "photo.jpg").exists()

    asyncio.run(exercise())
    registry = CloneRegistry(registry_path)
    try:
        pending = [row for row in clone_copy.copies(registry) if row["status"] == "pending"]
        assert len(pending) == 1
        finish(registry, pending[0]["id"])
        assert (roots[0] / "second.jpg").read_bytes() == b"second"
        assert len(clone_queue.jobs(registry)) == 2
    finally:
        registry.close()


@pytest.mark.parametrize("pause_after_queue", [False, True])
def test_bulk_clone_copy_pause_preserves_recovery(browser_copy_environment, monkeypatch, pause_after_queue):
    registry_path, source, roots = browser_copy_environment
    (source / "second.jpg").write_bytes(b"second")
    finish = clone_copy.finish_copy
    entered, release = threading.Event(), threading.Event()

    def gated_finish(registry, copy_id, *args, **kwargs):
        progress = kwargs["progress"]

        def gated_progress(message):
            if not entered.is_set() and (not pause_after_queue or message.startswith("Verified the copy")):
                entered.set()
                if not release.wait(10):
                    raise TimeoutError("Pause test timed out")
            progress(message)

        kwargs["progress"] = gated_progress
        return finish(registry, copy_id, *args, **kwargs)

    monkeypatch.setattr(clone_copy, "finish_copy", gated_finish)

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_marked_clone_copy(app, pilot)
            await pilot.click("#bulk-local-copy-confirm")
            try:
                assert await asyncio.to_thread(entered.wait, 5)
                await pilot.click("#bulk-local-copy-pause")
            finally:
                release.set()
            await app.workers.wait_for_complete()
            await pilot.pause()
            status = str(app.screen.query_one("#bulk-local-copy-status", Static).content)
            if pause_after_queue:
                assert "Paused after 1/2" in status and "journaled" not in status
            else:
                assert "Paused after 0/2" in status and "journaled" in status and "Copies" in status
            assert not (roots[0] / "second.jpg").exists()

    asyncio.run(exercise())
    registry = CloneRegistry(registry_path)
    try:
        copies = clone_copy.copies(registry)
        assert len(copies) == 1
        assert copies[0]["status"] == ("queued" if pause_after_queue else "pending")
        if not pause_after_queue:
            finish(registry, copies[0]["id"])
        assert (roots[0] / "photo.jpg").read_bytes() == b"photo data"
        assert len(clone_queue.jobs(registry)) == 1
    finally:
        registry.close()


def test_browser_copy_reports_journal_and_supports_resume(browser_copy_environment, monkeypatch):
    registry_path, source_dir, roots = browser_copy_environment
    finish = clone_copy.finish_copy

    def interrupt(*args, **kwargs):
        raise CloneError("simulated failure")

    monkeypatch.setattr(clone_copy, "finish_copy", interrupt)

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_browser_copy(app, pilot)
            await pilot.click("#clone-copy-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            message = str(app.screen.query_one("#clone-copy-status", Static).content)
            assert "simulated failure" in message and "copy-resume" in message
            assert not (roots[0] / "photo.jpg").exists()

    asyncio.run(exercise())
    registry = CloneRegistry(registry_path)
    try:
        copy_id = clone_copy.copies(registry)[0]["id"]
    finally:
        registry.close()
    monkeypatch.setattr(clone_copy, "finish_copy", finish)
    monkeypatch.setattr("dsync.cli._registry", lambda: CloneRegistry(registry_path))
    resumed = CliRunner().invoke(cli_app, ["clones", "copy-resume", copy_id], input="y\n")
    assert resumed.exit_code == 0, resumed.output
    assert (source_dir / "photo.jpg").exists()
    assert (roots[0] / "photo.jpg").read_bytes() == b"photo data"


def test_browser_copy_interruption_can_resume_in_tui(browser_copy_environment, monkeypatch):
    registry_path, source_dir, roots = browser_copy_environment
    finish = clone_copy.finish_copy

    def interrupt(*args, **kwargs):
        raise CloneError("simulated failure")

    monkeypatch.setattr(clone_copy, "finish_copy", interrupt)

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_browser_copy(app, pilot)
            await pilot.click("#clone-copy-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert "review it under Copies" in str(app.screen.query_one("#clone-copy-status", Static).content)
            monkeypatch.setattr(clone_copy, "finish_copy", finish)
            await pilot.click("#clone-copy-cancel")
            await pilot.press("escape")
            await pilot.pause()
            await pilot.click("#copy-jobs")
            await app.workers.wait_for_complete()
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()
            await pilot.click("#copy-jobs-apply")
            await pilot.click("#copy-resume-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert (roots[0] / "photo.jpg").read_bytes() == b"photo data"
            assert (source_dir / "photo.jpg").read_bytes() == b"photo data"

    asyncio.run(exercise())


def test_browser_copy_rejects_destination_outside_selected_set(browser_copy_environment, tmp_path):
    registry_path, source_dir, _ = browser_copy_environment
    other = tmp_path / "not-a-clone"
    other.mkdir()

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.click("#browse")
            await app.workers.wait_for_complete()
            await pilot.pause()
            source_pane, target_pane = list(app.screen.query(DirectoryPane))
            target_pane.load_directory(other)
            await app.workers.wait_for_complete()
            await pilot.pause()
            index = next(i for i, entry in enumerate(source_pane.entries) if entry[0] == "photo.jpg")
            source_pane.query_one(".directory-entries").highlighted = index
            await pilot.pause()
            await pilot.click(source_pane.query_one(".copy-to-other"))
            assert "selected clone set" in str(app.screen.query_one("#clone-copy-details", Static).content)
            assert app.screen.query_one("#clone-copy-confirm").disabled
            assert not (other / "photo.jpg").exists()
            assert (source_dir / "photo.jpg").exists()

    asyncio.run(exercise())


def test_browser_copy_never_overwrites_conflicting_destination(browser_copy_environment):
    registry_path, source_dir, roots = browser_copy_environment
    (roots[0] / "photo.jpg").write_bytes(b"keep")

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_browser_copy(app, pilot)
            await pilot.click("#clone-copy-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            message = str(app.screen.query_one("#clone-copy-status", Static).content)
            assert "different contents" in message and "copy-resume" in message
            assert (roots[0] / "photo.jpg").read_bytes() == b"keep"
            assert (source_dir / "photo.jpg").read_bytes() == b"photo data"

    asyncio.run(exercise())


def test_local_rename_file_and_directory_never_replaces_existing(tmp_path):
    registry_path = tmp_path / "state.sqlite3"
    source = tmp_path / "old"
    source.write_text("original")
    destination = tmp_path / "new"
    destination.write_text("keep")
    anchor = rename_anchor(tmp_path, "old")
    with pytest.raises(CloneError, match="already exists"):
        rename_local(registry_path, anchor, "new")
    assert source.read_text() == "original"
    assert destination.read_text() == "keep"
    destination.unlink()
    assert rename_local(registry_path, anchor, "new") == destination
    assert destination.read_text() == "original"

    folder = tmp_path / "folder"
    folder.mkdir()
    (folder / "child").write_text("contents")
    assert rename_local(registry_path, rename_anchor(tmp_path, "folder"), "renamed") == tmp_path / "renamed"
    assert (tmp_path / "renamed" / "child").read_text() == "contents"


@pytest.mark.parametrize("kind", ["file", "directory"])
def test_local_move_file_or_directory_never_overwrites(tmp_path, kind):
    source, target = tmp_path / "source", tmp_path / "target"
    source.mkdir()
    target.mkdir()
    if kind == "file":
        (source / "entry").write_text("contents")
        (target / "entry").write_text("keep")
    else:
        (source / "entry").mkdir()
        (source / "entry" / "child").write_text("contents")
        (target / "entry").mkdir()
        (target / "entry" / "child").write_text("keep")
    anchor, destination = rename_anchor(source, "entry"), directory_anchor(target)
    with pytest.raises(CloneError, match="already exists"):
        move_local(tmp_path / "state.sqlite3", anchor, destination)
    if kind == "file":
        assert (target / "entry").read_text() == "keep"
        (target / "entry").unlink()
    else:
        assert (target / "entry" / "child").read_text() == "keep"
        (target / "entry" / "child").unlink()
        (target / "entry").rmdir()
    assert move_local(tmp_path / "state.sqlite3", anchor, destination) == target / "entry"
    result = target / "entry" if kind == "file" else target / "entry" / "child"
    assert result.read_text() == "contents"
    assert not (source / "entry").exists()


def test_local_copy_verifies_data_and_never_overwrites(tmp_path):
    source, target = tmp_path / "source", tmp_path / "target"
    source.mkdir()
    target.mkdir()
    (source / "entry").write_bytes(b"contents")
    (target / "entry").write_bytes(b"keep")
    anchor, destination = rename_anchor(source, "entry"), directory_anchor(target)
    with pytest.raises(CloneError, match="already exists"):
        copy_local(tmp_path / "state.sqlite3", anchor, destination)
    assert (target / "entry").read_bytes() == b"keep"
    (target / "entry").unlink()
    assert copy_local(tmp_path / "state.sqlite3", anchor, destination) == target / "entry"
    assert (target / "entry").read_bytes() == (source / "entry").read_bytes() == b"contents"
    assert sorted(p.name for p in target.iterdir()) == ["entry"]


def test_local_copy_across_filesystems(tmp_path):
    shared = Path("/dev/shm")
    if not shared.is_dir() or not os.access(shared, os.W_OK) or shared.stat().st_dev == tmp_path.stat().st_dev:
        pytest.skip("No writable second filesystem available")
    source = tmp_path / "source"
    source.mkdir()
    (source / "entry").write_bytes(b"cross-device")
    with tempfile.TemporaryDirectory(prefix="dsync-test-", dir=shared) as directory:
        target = Path(directory)
        copy_local(tmp_path / "state.sqlite3", rename_anchor(source, "entry"), directory_anchor(target))
        assert (target / "entry").read_bytes() == (source / "entry").read_bytes() == b"cross-device"


def test_local_copy_rechecks_selection_and_preserves_partial_on_source_change(tmp_path):
    source, target = tmp_path / "source", tmp_path / "target"
    source.mkdir()
    target.mkdir()
    path = source / "entry"
    path.write_bytes(b"contents")
    anchor, destination = rename_anchor(source, "entry"), directory_anchor(target)
    path.write_bytes(b"changed")
    with pytest.raises(CloneError, match="changed since preview"):
        copy_local(tmp_path / "state.sqlite3", anchor, destination)
    anchor = rename_anchor(source, "entry")

    def change_source(done, total):
        path.write_bytes(b"changed again")

    with pytest.raises(CloneError, match="source changed during copying.*partial"):
        copy_local(tmp_path / "state.sqlite3", anchor, destination, change_source)
    assert path.read_bytes() == b"changed again"
    assert not (target / "entry").exists()
    assert len(list(target.glob(".dsync-local-copy-*.partial"))) == 1


def test_local_copy_never_overwrites_destination_created_during_copy(tmp_path, monkeypatch):
    source, target = tmp_path / "source", tmp_path / "target"
    source.mkdir()
    target.mkdir()
    (source / "entry").write_text("contents")
    publish = clone_queue._publish_partial

    def create_destination(*args, **kwargs):
        (target / "entry").write_text("keep")
        return publish(*args, **kwargs)

    monkeypatch.setattr("dsync.tui_local_copy.clone_queue._publish_partial", create_destination)
    with pytest.raises(CloneError, match="nothing was overwritten"):
        copy_local(tmp_path / "state.sqlite3", rename_anchor(source, "entry"), directory_anchor(target))
    assert (source / "entry").read_text() == "contents"
    assert (target / "entry").read_text() == "keep"
    assert len(list(target.glob(".dsync-local-copy-*.partial"))) == 1


def test_local_copy_detects_source_change_during_verification(tmp_path, monkeypatch):
    source, target = tmp_path / "source", tmp_path / "target"
    source.mkdir()
    target.mkdir()
    path = source / "entry"
    path.write_text("contents")
    publish = clone_queue._publish_partial

    def change_source(*args, **kwargs):
        path.write_text("changed")
        return publish(*args, **kwargs)

    monkeypatch.setattr("dsync.tui_local_copy.clone_queue._publish_partial", change_source)
    with pytest.raises(CloneError, match="source changed during copying"):
        copy_local(tmp_path / "state.sqlite3", rename_anchor(source, "entry"), directory_anchor(target))
    assert path.read_text() == "changed"
    assert not (target / "entry").exists()
    assert len(list(target.glob(".dsync-local-copy-*.partial"))) == 1


def test_local_copy_rejects_clone_paths(browser_copy_environment):
    registry_path, source, roots = browser_copy_environment
    (roots[0] / "entry").write_text("clone")
    with pytest.raises(CloneError, match="clone members"):
        copy_local(registry_path, rename_anchor(roots[0], "entry"), directory_anchor(source))
    with pytest.raises(CloneError, match="clone members"):
        copy_local(registry_path, rename_anchor(source, "photo.jpg"), directory_anchor(roots[0]))


def test_local_copy_rejects_symlink_aliases_to_clone_members(browser_copy_environment, tmp_path):
    registry_path, source, roots = browser_copy_environment
    nested = roots[0] / "nested"
    nested.mkdir()
    (nested / "entry").write_text("clone")
    alias = tmp_path / "alias"
    alias.symlink_to(roots[0], target_is_directory=True)
    with pytest.raises(CloneError, match="canonical paths"):
        copy_local(registry_path, rename_anchor(alias / "nested", "entry"), directory_anchor(source))
    with pytest.raises(CloneError, match="canonical paths"):
        copy_local(registry_path, rename_anchor(source, "photo.jpg"), directory_anchor(alias / "nested"))


def test_local_directory_copy_verifies_tree_and_refuses_symlinks(tmp_path):
    source, target = tmp_path / "source", tmp_path / "target"
    (source / "entry" / "nested").mkdir(parents=True)
    target.mkdir()
    (source / "entry" / "nested" / "photo.jpg").write_bytes(b"photo")
    result = copy_local(
        tmp_path / "state.sqlite3", rename_anchor(source, "entry"), directory_anchor(target)
    )
    assert result == target / "entry"
    assert (source / "entry" / "nested" / "photo.jpg").read_bytes() == b"photo"
    assert (target / "entry" / "nested" / "photo.jpg").read_bytes() == b"photo"

    (target / "existing").mkdir()
    (target / "existing" / "keep").write_text("keep")
    (source / "existing").mkdir()
    with pytest.raises(CloneError, match="already exists"):
        copy_local(
            tmp_path / "state.sqlite3", rename_anchor(source, "existing"), directory_anchor(target)
        )
    assert (target / "existing" / "keep").read_text() == "keep"

    (source / "unsafe").mkdir()
    (source / "unsafe" / "link").symlink_to(source / "entry" / "nested" / "photo.jpg")
    with pytest.raises(CloneError, match="symlink"):
        copy_local(
            tmp_path / "state.sqlite3", rename_anchor(source, "unsafe"), directory_anchor(target)
        )
    assert not (target / "unsafe").exists()


@pytest.mark.parametrize("size", [(80, 24), (120, 40)])
@pytest.mark.parametrize("kind", ["file", "directory"])
def test_browser_local_copy_without_clone_set_requires_confirmation(tmp_path, monkeypatch, size, kind):
    source, target = tmp_path / "source", tmp_path / "target"
    source.mkdir()
    target.mkdir()
    if kind == "file":
        (source / "entry").write_text("contents")
    else:
        (source / "entry" / "nested").mkdir(parents=True)
        (source / "entry" / "nested" / "photo.jpg").write_bytes(b"photo")
    monkeypatch.setenv("HOME", str(source))

    async def exercise():
        app = DsyncApp(tmp_path / "state.sqlite3")
        async with app.run_test(size=size) as pilot:
            await pilot.click("#browse")
            await app.workers.wait_for_complete()
            await pilot.pause()
            left, right = list(app.screen.query(DirectoryPane))
            assert left.query_one(".directory-entries").region.height > 0
            right.query_one(".directory-path", Input).value = str(target)
            await pilot.click(right.query_one(".open"))
            await app.workers.wait_for_complete()
            await pilot.pause()
            left.query_one(".directory-entries").highlighted = next(
                i for i, entry in enumerate(left.entries) if entry[0] == "entry"
            )
            await pilot.pause()
            await pilot.click(left.query_one(".copy-local"))
            assert isinstance(app.screen, LocalCopyScreen)
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert str(target / "entry") in str(app.screen.query_one("#local-copy-details", Static).content)
            await pilot.press("escape")
            assert not (target / "entry").exists()
            await pilot.click(left.query_one(".copy-local"))
            await app.workers.wait_for_complete()
            await pilot.pause()
            await pilot.click("#local-copy-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            if kind == "file":
                assert (source / "entry").read_text() == (target / "entry").read_text() == "contents"
            else:
                assert (source / "entry" / "nested" / "photo.jpg").read_bytes() == b"photo"
                assert (target / "entry" / "nested" / "photo.jpg").read_bytes() == b"photo"
            assert any(entry[0] == "entry" for entry in right.entries)

    asyncio.run(exercise())


@pytest.mark.parametrize("kind", ["file", "directory"])
def test_local_delete_removes_only_selected_entry(tmp_path, kind):
    source = tmp_path / "source"
    source.mkdir()
    entry = source / "entry"
    if kind == "file":
        entry.write_text("contents")
    else:
        (entry / "nested").mkdir(parents=True)
        (entry / "nested" / "child").write_text("contents")
    (source / "keep").write_text("keep")
    delete_local(tmp_path / "state.sqlite3", rename_anchor(source, "entry"),
                 ".dsync-local-delete-test--entry")
    assert not entry.exists()
    assert (source / "keep").read_text() == "keep"
    assert sorted(p.name for p in source.iterdir()) == ["keep"]


def test_local_delete_removes_directory_tree_and_rejects_changed_entry(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    entry = source / "entry"
    (entry / "nested").mkdir(parents=True)
    (entry / "keep").write_text("contents")
    (entry / "nested" / "file").write_text("more")
    delete_local(tmp_path / "state.sqlite3", rename_anchor(source, "entry"), ".stage")
    assert not entry.exists() and not (source / ".stage").exists()
    file = source / "file"
    file.write_text("first")
    anchor = rename_anchor(source, "file")
    file.write_text("changed")
    with pytest.raises(CloneError, match="changed since preview"):
        delete_local(tmp_path / "state.sqlite3", anchor, ".stage")
    assert file.read_text() == "changed"


def test_local_delete_refuses_symlinks_in_directory_trees(tmp_path):
    source, outside = tmp_path / "source", tmp_path / "outside"
    (source / "entry").mkdir(parents=True)
    outside.write_text("keep")
    (source / "entry" / "link").symlink_to(outside)
    with pytest.raises(CloneError, match="symlink"):
        delete_local(tmp_path / "state.sqlite3", rename_anchor(source, "entry"), ".stage")
    assert outside.read_text() == "keep"
    assert (source / "entry" / "link").is_symlink()


def test_local_delete_refuses_mounted_directory_during_removal(tmp_path, monkeypatch):
    source = tmp_path / "source"
    (source / "entry" / "nested").mkdir(parents=True)
    (source / "entry" / "nested" / "keep").write_text("contents")
    monkeypatch.setattr(
        "dsync.tui_local_delete._mount_id",
        lambda fd: 2 if os.readlink(f"/proc/self/fd/{fd}").endswith("/nested") else 1,
    )
    with pytest.raises(CloneError, match="mounted directory"):
        delete_local(tmp_path / "state.sqlite3", rename_anchor(source, "entry"), ".stage")
    assert (source / ".stage" / "nested" / "keep").read_text() == "contents"


def test_local_delete_preflight_refuses_nested_mounts(tmp_path, monkeypatch):
    from io import StringIO
    from dsync.tui_local_delete import _check_mounts

    tree = tmp_path / "source with space"
    mount = tree / "nested"
    escaped = str(mount).replace(" ", "\\040")
    monkeypatch.setattr(
        "dsync.tui_local_delete.open",
        lambda *args, **kwargs: StringIO(f"10 1 0:1 / {escaped} rw - ext4 /dev/test rw\n"),
        raising=False,
    )
    with pytest.raises(CloneError, match="mount point"):
        _check_mounts(tree)


def test_local_delete_rejects_directory_tree_changed_since_preview(tmp_path):
    from dsync.tui_local_delete import _validate

    source = tmp_path / "source"
    (source / "entry" / "nested").mkdir(parents=True)
    (source / "entry" / "nested" / "keep").write_text("contents")
    anchor = rename_anchor(source, "entry")
    registry = CloneRegistry(tmp_path / "state.sqlite3")
    try:
        clone_copy._schema(registry)
        preview = _validate(registry, anchor, ".stage")
    finally:
        registry.close()
    (source / "entry" / "nested" / "new").write_text("new")
    with pytest.raises(CloneError, match="changed since preview"):
        delete_local(tmp_path / "state.sqlite3", anchor, ".stage", expected_manifest=preview)
    assert (source / "entry" / "nested" / "new").read_text() == "new"
    assert not (source / ".stage").exists()


def test_local_delete_rejects_clone_paths_pending_sources_and_aliases(browser_copy_environment, tmp_path):
    registry_path, source, roots = browser_copy_environment
    nested = roots[0] / "nested"
    nested.mkdir()
    (nested / "entry").write_text("clone")
    with pytest.raises(CloneError, match="clone members"):
        delete_local(registry_path, rename_anchor(nested, "entry"), ".stage")
    alias = tmp_path / "alias"
    alias.symlink_to(roots[0], target_is_directory=True)
    with pytest.raises(CloneError, match="canonical path"):
        delete_local(registry_path, rename_anchor(alias / "nested", "entry"), ".stage")
    registry = CloneRegistry(registry_path)
    try:
        clone_copy.start_copy(registry, "Photos", 1, source / "photo.jpg", "photo.jpg")
    finally:
        registry.close()
    with pytest.raises(CloneError, match="pending copy references"):
        delete_local(registry_path, rename_anchor(source, "photo.jpg"), ".stage")
    assert (source / "photo.jpg").read_bytes() == b"photo data"
    assert (nested / "entry").read_text() == "clone"


def test_local_delete_keeps_changed_staged_file(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir()
    (source / "entry").write_text("contents")
    stage = ".dsync-local-delete-test--entry"
    hash_at = clone_rename._hash_at

    def change_stage(fd, name, progress=None):
        result = hash_at(fd, name, progress)
        if name == stage:
            (source / stage).write_text("changed")
        return result

    monkeypatch.setattr("dsync.tui_local_delete.clone_rename._hash_at", change_stage)
    with pytest.raises(CloneError, match="No deletion was attempted"):
        delete_local(tmp_path / "state.sqlite3", rename_anchor(source, "entry"), stage)
    assert not (source / "entry").exists()
    assert (source / stage).read_text() == "changed"


def test_local_delete_reports_uncertainty_after_unlink(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir()
    (source / "entry").write_text("contents")
    unlink = os.unlink

    def fail_after_unlink(*args, **kwargs):
        unlink(*args, **kwargs)
        raise OSError("simulated failure")

    monkeypatch.setattr("dsync.tui_local_delete.os.unlink", fail_after_unlink)
    monkeypatch.setattr(os, "supports_dir_fd", os.supports_dir_fd | {fail_after_unlink})
    with pytest.raises(CloneError, match="Deletion may be incomplete or complete"):
        delete_local(tmp_path / "state.sqlite3", rename_anchor(source, "entry"), ".stage")
    assert not (source / "entry").exists()
    assert not (source / ".stage").exists()


def test_local_delete_refuses_directory_changed_after_staging(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir()
    (source / "entry").mkdir()
    stage = ".stage"
    rename = clone_rename.rename_noreplace

    def populate_stage(fd, old, new, **kwargs):
        rename(fd, old, new, **kwargs)
        if new == stage:
            (source / stage / "keep").write_text("contents")

    monkeypatch.setattr("dsync.tui_local_delete.rename_noreplace", populate_stage)
    with pytest.raises(CloneError, match="No deletion was attempted"):
        delete_local(tmp_path / "state.sqlite3", rename_anchor(source, "entry"), stage)
    assert (source / stage / "keep").read_text() == "contents"


def test_local_delete_reports_partially_deleted_tree(tmp_path, monkeypatch):
    source = tmp_path / "source"
    (source / "entry").mkdir(parents=True)
    (source / "entry" / "a").write_text("first")
    (source / "entry" / "b").write_text("second")
    unlink = os.unlink

    def fail_after_first(name, *args, **kwargs):
        unlink(name, *args, **kwargs)
        if name == "a":
            raise OSError("simulated interruption")

    monkeypatch.setattr("dsync.tui_local_delete.os.unlink", fail_after_first)
    monkeypatch.setattr(os, "supports_dir_fd", os.supports_dir_fd | {fail_after_first})
    with pytest.raises(CloneError, match="Deletion may be incomplete or complete"):
        delete_local(tmp_path / "state.sqlite3", rename_anchor(source, "entry"), ".stage")
    assert not (source / ".stage" / "a").exists()
    assert (source / ".stage" / "b").read_text() == "second"


@pytest.mark.parametrize("size", [(80, 24), (120, 40)])
@pytest.mark.parametrize("kind", ["file", "directory"])
def test_browser_local_delete_requires_confirmation(tmp_path, monkeypatch, size, kind):
    source = tmp_path / "source"
    source.mkdir()
    entry = source / "entry"
    if kind == "file":
        entry.write_text("contents")
    else:
        entry.mkdir()
        (entry / "nested").write_text("contents")
    monkeypatch.setenv("HOME", str(source))

    async def exercise():
        app = DsyncApp(tmp_path / "state.sqlite3")
        async with app.run_test(size=size) as pilot:
            await pilot.click("#browse")
            await app.workers.wait_for_complete()
            await pilot.pause()
            left = list(app.screen.query(DirectoryPane))[0]
            assert left.query_one(".directory-entries").region.height > 0
            left.query_one(".directory-entries").highlighted = next(
                i for i, item in enumerate(left.entries) if item[0] == "entry"
            )
            await pilot.pause()
            await pilot.click(left.query_one(".delete-local"))
            assert isinstance(app.screen, LocalDeleteScreen)
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert app.screen.query_one("#local-delete-confirm").disabled
            await pilot.press("escape")
            assert entry.exists()
            await pilot.click(left.query_one(".delete-local"))
            await app.workers.wait_for_complete()
            await pilot.pause()
            app.screen.query_one("#local-delete-confirmation", Input).value = "DELETE"
            await pilot.pause()
            await pilot.click("#local-delete-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert not entry.exists()
            assert not any(item[0] == "entry" for item in left.entries)

    asyncio.run(exercise())


async def open_marked_local_delete(app, pilot, names):
    await pilot.click("#browse")
    await app.workers.wait_for_complete()
    await pilot.pause()
    pane = list(app.screen.query(DirectoryPane))[0]
    for name in names:
        pane.query_one(".directory-entries").highlighted = next(
            i for i, item in enumerate(pane.entries) if item[0] == name
        )
        await pilot.pause()
        await pilot.click(pane.query_one(".mark-entry"))
        await pilot.pause(0.25)
    await pilot.click(pane.query_one(".delete-marked"))
    await app.workers.wait_for_complete()
    await pilot.pause()
    assert isinstance(app.screen, BulkLocalDeleteScreen)
    return pane


@pytest.mark.parametrize("size", [(80, 24), (120, 40)])
def test_bulk_local_rename_previews_and_renames_only_marked(tmp_path, monkeypatch, size):
    source = tmp_path / "source"
    source.mkdir()
    (source / "file").write_text("contents")
    (source / "folder").mkdir()
    (source / "keep").write_text("keep")
    monkeypatch.setenv("HOME", str(source))

    async def exercise():
        app = DsyncApp(tmp_path / "state.sqlite3")
        async with app.run_test(size=size) as pilot:
            await pilot.click("#browse")
            await app.workers.wait_for_complete()
            await pilot.pause()
            pane = list(app.screen.query(DirectoryPane))[0]
            assert pane.query_one(".directory-entries").region.height > 0
            for name in ("folder", "file"):
                pane.query_one(".directory-entries").highlighted = next(
                    i for i, item in enumerate(pane.entries) if item[0] == name
                )
                await pilot.pause()
                await pilot.click(pane.query_one(".mark-entry"))
                await pilot.pause(0.25)
            await pilot.click(pane.query_one(".rename-marked"))
            assert isinstance(app.screen, BulkLocalRenameScreen)
            assert {anchor.name for anchor in app.screen.sources} == {"file", "folder"}
            app.screen.query_one("#bulk-rename-prefix", Input).value = "new-"
            await pilot.click("#bulk-local-rename-preview")
            await app.workers.wait_for_complete()
            await pilot.pause()
            details = str(app.screen.query_one("#bulk-local-rename-details", Static).content)
            assert str(source / "new-file") in details and str(source / "new-folder") in details
            assert (source / "file").exists() and (source / "folder").exists()
            await pilot.click("#bulk-local-rename-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert (source / "new-file").read_text() == "contents"
            assert (source / "new-folder").is_dir()
            assert (source / "keep").read_text() == "keep"
            assert not pane.marked

    asyncio.run(exercise())


def test_bulk_local_rename_rejects_collisions_and_changed_sources(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "a").write_text("one")
    (source / "b").write_text("two")
    anchors = (rename_anchor(source, "a"), rename_anchor(source, "b"))
    (source / "new-b").write_text("keep")
    with pytest.raises(CloneError, match="Destination already exists"):
        _validate_rename_batch(tmp_path / "state.sqlite3", anchors, "new-", "")
    assert (source / "a").exists() and (source / "new-b").read_text() == "keep"
    (source / "new-b").unlink()
    (source / "b").write_text("changed")
    with pytest.raises(CloneError, match="changed since preview"):
        _validate_rename_batch(tmp_path / "state.sqlite3", anchors, "new-", "")
    assert (source / "a").exists() and (source / "b").read_text() == "changed"


def test_bulk_local_rename_stops_after_first_failure(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir()
    (source / "a").write_text("a")
    (source / "b").write_text("b")
    (source / "c").write_text("c")
    monkeypatch.setenv("HOME", str(source))
    from dsync.tui_bulk_local_rename import rename_local as real_rename

    def interrupt(registry_path, anchor, name):
        if anchor.name == "b":
            raise CloneError("test failure")
        return real_rename(registry_path, anchor, name)

    monkeypatch.setattr("dsync.tui_bulk_local_rename.rename_local", interrupt)

    async def exercise():
        app = DsyncApp(tmp_path / "state.sqlite3")
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.click("#browse")
            await app.workers.wait_for_complete()
            await pilot.pause()
            pane = list(app.screen.query(DirectoryPane))[0]
            for name in ("a", "b", "c"):
                pane.query_one(".directory-entries").highlighted = next(
                    i for i, item in enumerate(pane.entries) if item[0] == name
                )
                await pilot.pause()
                await pilot.click(pane.query_one(".mark-entry"))
                await pilot.pause(0.25)
            await pilot.click(pane.query_one(".rename-marked"))
            app.screen.query_one("#bulk-rename-prefix", Input).value = "new-"
            await pilot.click("#bulk-local-rename-preview")
            await app.workers.wait_for_complete()
            await pilot.pause()
            await pilot.click("#bulk-local-rename-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            status = str(app.screen.query_one("#bulk-local-rename-status", Static).content)
            assert "Renamed 1/3" in status and "stopped at b" in status
            assert (source / "new-a").read_text() == "a"
            assert (source / "b").read_text() == "b" and (source / "c").read_text() == "c"
            await pilot.press("escape")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert set(pane.marked) == {"b", "c"}

    asyncio.run(exercise())


@pytest.mark.parametrize("size", [(80, 24), (120, 40)])
def test_bulk_local_delete_requires_confirmation_and_deletes_only_marked(tmp_path, monkeypatch, size):
    source = tmp_path / "source"
    source.mkdir()
    (source / "file").write_text("contents")
    (source / "folder").mkdir()
    (source / "keep").write_text("keep")
    monkeypatch.setenv("HOME", str(source))

    async def exercise():
        app = DsyncApp(tmp_path / "state.sqlite3")
        async with app.run_test(size=size) as pilot:
            pane = await open_marked_local_delete(app, pilot, ("file", "folder"))
            assert pane.query_one(".directory-entries").region.height > 0
            details = str(app.screen.query_one("#bulk-local-delete-details", Static).content)
            for anchor, stage in app.screen.entries:
                assert str(source / anchor.name) in details and str(source / stage) in details
            assert app.screen.query_one("#bulk-local-delete-confirm").disabled
            app.screen.query_one("#bulk-local-delete-confirmation", Input).value = "delete"
            await pilot.pause()
            assert app.screen.query_one("#bulk-local-delete-confirm").disabled
            await pilot.press("escape")
            assert (source / "file").exists() and (source / "folder").exists()
            await pilot.click(pane.query_one(".delete-marked"))
            await app.workers.wait_for_complete()
            await pilot.pause()
            app.screen.query_one("#bulk-local-delete-confirmation", Input).value = "DELETE"
            await pilot.pause()
            delete_screen = app.screen
            await pilot.click("#bulk-local-delete-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            await app.workers.wait_for_complete()
            for _ in range(20):
                if len(delete_screen.completed) == 2:
                    break
                await pilot.pause(0.1)
            assert not (source / "file").exists() and not (source / "folder").exists()
            assert (source / "keep").read_text() == "keep"
            assert len(delete_screen.completed) == 2
            assert not pane.marked

    asyncio.run(exercise())


def test_bulk_local_delete_rechecks_all_entries_before_deleting(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir()
    for name in ("a", "b"):
        (source / name).write_text(name)
    monkeypatch.setenv("HOME", str(source))

    async def exercise():
        app = DsyncApp(tmp_path / "state.sqlite3")
        async with app.run_test(size=(120, 40)) as pilot:
            pane = await open_marked_local_delete(app, pilot, ("a", "b"))
            app.screen.query_one("#bulk-local-delete-confirmation", Input).value = "DELETE"
            await pilot.pause()
            assert not app.screen.query_one("#bulk-local-delete-confirm").disabled
            (source / "b").write_text("changed")
            await pilot.click("#bulk-local-delete-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            status = str(app.screen.query_one("#bulk-local-delete-status", Static).content)
            assert "before deleting any entries" in status and "changed since preview" in status
            assert (source / "a").read_text() == "a"
            assert (source / "b").read_text() == "changed"
            assert set(pane.marked) == {"a", "b"}

    asyncio.run(exercise())


def test_bulk_local_delete_confirms_nonempty_directory_tree(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir()
    (source / "file").write_text("keep")
    (source / "folder").mkdir()
    (source / "folder" / "child").write_text("keep")
    monkeypatch.setenv("HOME", str(source))

    async def exercise():
        app = DsyncApp(tmp_path / "state.sqlite3")
        async with app.run_test(size=(80, 24)) as pilot:
            await open_marked_local_delete(app, pilot, ("file", "folder"))
            app.screen.query_one("#bulk-local-delete-confirmation", Input).value = "DELETE"
            await pilot.pause()
            assert not app.screen.query_one("#bulk-local-delete-confirm").disabled
            await pilot.click("#bulk-local-delete-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert not (source / "file").exists() and not (source / "folder").exists()

    asyncio.run(exercise())


def test_bulk_local_delete_rechecks_tree_before_any_deletion(tmp_path, monkeypatch):
    source = tmp_path / "source"
    (source / "folder" / "nested").mkdir(parents=True)
    (source / "folder" / "nested" / "file").write_text("original")
    (source / "other").write_text("keep")
    monkeypatch.setenv("HOME", str(source))

    async def exercise():
        app = DsyncApp(tmp_path / "state.sqlite3")
        async with app.run_test(size=(120, 40)) as pilot:
            await open_marked_local_delete(app, pilot, ("other", "folder"))
            (source / "folder" / "nested" / "new").write_text("new")
            app.screen.query_one("#bulk-local-delete-confirmation", Input).value = "DELETE"
            await pilot.pause()
            await pilot.click("#bulk-local-delete-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert "changed since preview" in str(app.screen.query_one("#bulk-local-delete-status", Static).content)
            assert (source / "other").read_text() == "keep"
            assert (source / "folder" / "nested" / "new").read_text() == "new"

    asyncio.run(exercise())


def test_bulk_local_delete_stops_after_failure_and_preserves_staged_entry(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir()
    for name in ("a", "b", "c"):
        (source / name).write_text(name)
    monkeypatch.setenv("HOME", str(source))

    def fail_second(registry_path, anchor, stage, progress):
        if anchor.name == "b":
            (source / anchor.name).rename(source / stage)
            raise CloneError(f"No deletion was attempted; check staged: {source / stage}")
        delete_local(registry_path, anchor, stage, progress)

    monkeypatch.setattr("dsync.tui_bulk_local_delete.delete_local", fail_second)

    async def exercise():
        app = DsyncApp(tmp_path / "state.sqlite3")
        async with app.run_test(size=(120, 40)) as pilot:
            pane = await open_marked_local_delete(app, pilot, ("a", "b", "c"))
            stage = next(stage for anchor, stage in app.screen.entries if anchor.name == "b")
            app.screen.query_one("#bulk-local-delete-confirmation", Input).value = "DELETE"
            await pilot.pause()
            await pilot.click("#bulk-local-delete-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            status = str(app.screen.query_one("#bulk-local-delete-status", Static).content)
            assert "Deleted 1/3" in status and "stopped at b" in status and str(source / stage) in status
            assert not (source / "a").exists()
            assert (source / stage).read_text() == "b"
            assert (source / "c").read_text() == "c"
            await pilot.press("escape")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert set(pane.marked) == {"b", "c"}

    asyncio.run(exercise())


def test_bulk_local_delete_preflight_accepts_directories_and_rejects_staging_collisions(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "a").write_text("a")
    (source / "folder").mkdir()
    (source / "folder" / "keep").write_text("keep")
    entries = ((rename_anchor(source, "a"), ".stage-a"), (rename_anchor(source, "folder"), ".stage-folder"))
    _validate_delete_batch(tmp_path / "state.sqlite3", entries)
    (source / ".stage-folder").write_text("keep")
    entries = ((rename_anchor(source, "a"), ".stage-a"), (rename_anchor(source, "folder"), ".stage-folder"))
    with pytest.raises(CloneError, match="staging name already exists"):
        _validate_delete_batch(tmp_path / "state.sqlite3", entries)
    assert (source / "a").read_text() == "a"
    assert (source / ".stage-folder").read_text() == "keep"


def test_bulk_local_delete_preflight_protects_clone_and_pending_sources(browser_copy_environment, tmp_path):
    registry_path, source, roots = browser_copy_environment
    (roots[0] / "entry").write_text("clone")
    with pytest.raises(CloneError, match="clone members"):
        _validate_delete_batch(registry_path, ((rename_anchor(roots[0], "entry"), ".stage"),))
    (roots[0] / "nested").mkdir()
    (roots[0] / "nested" / "entry").write_text("clone")
    alias = tmp_path / "alias"
    alias.symlink_to(roots[0], target_is_directory=True)
    with pytest.raises(CloneError, match="canonical path"):
        _validate_delete_batch(registry_path, ((rename_anchor(alias / "nested", "entry"), ".stage"),))
    registry = CloneRegistry(registry_path)
    try:
        clone_copy.start_copy(registry, "Photos", 1, source / "photo.jpg", "photo.jpg")
    finally:
        registry.close()
    with pytest.raises(CloneError, match="pending copy references"):
        _validate_delete_batch(registry_path, ((rename_anchor(source, "photo.jpg"), ".stage"),))
    assert (source / "photo.jpg").read_bytes() == b"photo data"
    assert (roots[0] / "entry").read_text() == "clone"


def test_bulk_local_delete_preflight_surfaces_symlink_loop_and_protects_registry(tmp_path):
    registry_path = tmp_path / "state.sqlite3"
    registry = CloneRegistry(registry_path)
    clone_copy._schema(registry)
    registry.close()
    with pytest.raises(CloneError, match="registry"):
        _validate_delete_batch(registry_path, ((rename_anchor(tmp_path, registry_path.name), ".stage"),))
    source = tmp_path / "source"
    source.mkdir()
    (source / "file").write_text("keep")
    anchor = rename_anchor(source, "file")
    source.rename(tmp_path / "saved")
    source.symlink_to(source, target_is_directory=True)
    with pytest.raises(CloneError, match="source"):
        _validate_delete_batch(registry_path, ((anchor, ".stage"),))
    assert (tmp_path / "saved" / "file").read_text() == "keep"


@pytest.mark.parametrize("operation", ["copy", "delete"])
def test_local_operation_worker_completes_when_screen_closes(tmp_path, monkeypatch, operation):
    source, target = tmp_path / "source", tmp_path / "target"
    source.mkdir()
    target.mkdir()
    (source / "entry").write_text("contents")
    monkeypatch.setenv("HOME", str(source))
    started, release = threading.Event(), threading.Event()
    real_operation = copy_local if operation == "copy" else delete_local

    def blocked_operation(*args, **kwargs):
        started.set()
        if not release.wait(5):
            raise RuntimeError("Timed out waiting to release local operation")
        return real_operation(*args, **kwargs)

    monkeypatch.setattr(f"dsync.tui_local_{operation}.{operation}_local", blocked_operation)

    async def exercise():
        app = DsyncApp(tmp_path / "state.sqlite3")
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.click("#browse")
            await app.workers.wait_for_complete()
            await pilot.pause()
            left, right = list(app.screen.query(DirectoryPane))
            right.query_one(".directory-path", Input).value = str(target)
            await pilot.click(right.query_one(".open"))
            await app.workers.wait_for_complete()
            await pilot.pause()
            left.query_one(".directory-entries").highlighted = next(
                i for i, item in enumerate(left.entries) if item[0] == "entry"
            )
            await pilot.pause()
            await pilot.click(left.query_one(f".{operation}-local"))
            if operation == "delete":
                await app.workers.wait_for_complete()
                await pilot.pause()
                app.screen.query_one("#local-delete-confirmation", Input).value = "DELETE"
                await pilot.pause()
            else:
                await app.workers.wait_for_complete()
                await pilot.pause()
            await pilot.click(f"#local-{operation}-confirm")
            try:
                assert await asyncio.to_thread(started.wait, 5)
                workers = list(app.workers)
                assert workers
            finally:
                release.set()
            await app.workers.wait_for_complete(workers)
            await pilot.pause()
            assert (source / "entry").exists() == (operation == "copy")
            assert (target / "entry").exists() == (operation == "copy")

    asyncio.run(exercise())


def test_local_move_rechecks_source_and_destination_and_rejects_self_move(tmp_path):
    source, target = tmp_path / "source", tmp_path / "target"
    source.mkdir()
    target.mkdir()
    (source / "entry").write_text("contents")
    anchor, destination = rename_anchor(source, "entry"), directory_anchor(target)
    (source / "entry").write_text("changed")
    with pytest.raises(CloneError, match="changed since preview"):
        move_local(tmp_path / "state.sqlite3", anchor, destination)
    anchor = rename_anchor(source, "entry")
    target.rename(tmp_path / "former")
    target.mkdir()
    with pytest.raises(CloneError, match="destination directory changed"):
        move_local(tmp_path / "state.sqlite3", anchor, destination)
    (source / "folder" / "child").mkdir(parents=True)
    with pytest.raises(CloneError, match="inside itself"):
        move_local(tmp_path / "state.sqlite3", rename_anchor(source, "folder"),
                   directory_anchor(source / "folder" / "child"))
    assert (source / "entry").read_text() == "changed"


def test_local_move_blocks_clone_paths_and_pending_copy_sources(browser_copy_environment):
    registry_path, source, roots = browser_copy_environment
    (roots[0] / "entry").write_text("clone")
    with pytest.raises(CloneError, match="clone members"):
        move_local(registry_path, rename_anchor(roots[0], "entry"), directory_anchor(source))
    with pytest.raises(CloneError, match="clone members"):
        move_local(registry_path, rename_anchor(source, "photo.jpg"), directory_anchor(roots[0]))
    registry = CloneRegistry(registry_path)
    try:
        clone_copy.start_copy(registry, "Photos", 1, source / "photo.jpg", "photo.jpg")
    finally:
        registry.close()
    other = source / "other"
    other.mkdir()
    with pytest.raises(CloneError, match="pending copy references"):
        move_local(registry_path, rename_anchor(source, "photo.jpg"), directory_anchor(other))
    assert (source / "photo.jpg").read_bytes() == b"photo data"


def test_local_move_reports_failure_before_and_after_atomic_move(tmp_path, monkeypatch):
    source, target = tmp_path / "source", tmp_path / "target"
    source.mkdir()
    target.mkdir()
    (source / "entry").write_text("contents")
    anchor, destination = rename_anchor(source, "entry"), directory_anchor(target)

    def cross_device(*args, **kwargs):
        raise OSError(errno.EXDEV, "Cross-device link")

    with monkeypatch.context() as patch:
        patch.setattr("dsync.tui_local_move.rename_noreplace", cross_device)
        with pytest.raises(CloneError, match="No move was performed"):
            move_local(tmp_path / "state.sqlite3", anchor, destination)
    assert (source / "entry").read_text() == "contents"

    def fail_sync(fd):
        raise OSError("simulated failure")

    with monkeypatch.context() as patch:
        patch.setattr("dsync.tui_local_move.os.fsync", fail_sync)
        with pytest.raises(CloneError, match="move may have completed"):
            move_local(tmp_path / "state.sqlite3", anchor, destination)
    assert (target / "entry").read_text() == "contents"
    assert not (source / "entry").exists()


def test_local_move_never_replaces_destination_created_after_preview(tmp_path, monkeypatch):
    source, target = tmp_path / "source", tmp_path / "target"
    source.mkdir()
    target.mkdir()
    (source / "entry").write_text("contents")
    from dsync.tui_local_move import rename_noreplace

    def create_destination(*args, **kwargs):
        (target / "entry").write_text("keep")
        rename_noreplace(*args, **kwargs)

    monkeypatch.setattr("dsync.tui_local_move.rename_noreplace", create_destination)
    with pytest.raises(CloneError, match="nothing was overwritten"):
        move_local(tmp_path / "state.sqlite3", rename_anchor(source, "entry"), directory_anchor(target))
    assert (source / "entry").read_text() == "contents"
    assert (target / "entry").read_text() == "keep"


@pytest.mark.parametrize("kind", ["file", "directory"])
@pytest.mark.parametrize("size", [(80, 24), (120, 40)])
def test_browser_local_move_works_without_a_clone_set(tmp_path, monkeypatch, kind, size):
    source, target = tmp_path / "source", tmp_path / "target"
    source.mkdir()
    target.mkdir()
    if kind == "file":
        (source / "entry").write_text("contents")
    else:
        (source / "entry").mkdir()
        (source / "entry" / "child").write_text("contents")
    monkeypatch.setenv("HOME", str(source))

    async def exercise():
        app = DsyncApp(tmp_path / "state.sqlite3")
        async with app.run_test(size=size) as pilot:
            await pilot.click("#browse")
            await app.workers.wait_for_complete()
            await pilot.pause()
            left, right = list(app.screen.query(DirectoryPane))
            assert left.query_one(".directory-entries").region.height > 0
            right.query_one(".directory-path", Input).value = str(target)
            await pilot.click(right.query_one(".open"))
            await app.workers.wait_for_complete()
            await pilot.pause()
            left.query_one(".directory-entries").highlighted = next(
                i for i, entry in enumerate(left.entries) if entry[0] == "entry"
            )
            await pilot.pause()
            await pilot.click(left.query_one(".move-local"))
            assert isinstance(app.screen, LocalMoveScreen)
            assert "no clone job" in str(app.screen.query_one("#local-move-warning", Static).content)
            assert str(target / "entry") in str(app.screen.query_one("#local-move-details", Static).content)
            await pilot.press("escape")
            assert (source / "entry").exists()
            await pilot.click(left.query_one(".move-local"))
            await pilot.click("#local-move-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            result = target / "entry" if kind == "file" else target / "entry" / "child"
            assert result.read_text() == "contents"
            assert not (source / "entry").exists()
            assert any(entry[0] == "entry" for entry in right.entries)

    asyncio.run(exercise())


@pytest.mark.parametrize("size", [(80, 24), (120, 40)])
def test_browser_bulk_local_move_confirms_files_and_directories(tmp_path, monkeypatch, size):
    source, target = tmp_path / "source", tmp_path / "target"
    source.mkdir()
    target.mkdir()
    (source / "file").write_text("file")
    (source / "folder").mkdir()
    (source / "folder" / "child").write_text("child")
    monkeypatch.setenv("HOME", str(source))

    async def exercise():
        app = DsyncApp(tmp_path / "state.sqlite3")
        async with app.run_test(size=size) as pilot:
            await pilot.click("#browse")
            await app.workers.wait_for_complete()
            await pilot.pause()
            left, right = list(app.screen.query(DirectoryPane))
            assert left.query_one(".directory-entries").region.height > 0
            right.query_one(".directory-path", Input).value = str(target)
            await pilot.click(right.query_one(".open"))
            await app.workers.wait_for_complete()
            await pilot.pause()
            for name in ("file", "folder"):
                left.query_one(".directory-entries").highlighted = next(
                    i for i, entry in enumerate(left.entries) if entry[0] == name
                )
                await pilot.pause()
                await pilot.click(left.query_one(".mark-entry"))
                await pilot.pause(0.25)
            assert set(left.marked) == {"file", "folder"}
            await pilot.click(left.query_one(".move-marked"))
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert isinstance(app.screen, BulkLocalMoveScreen)
            details = str(app.screen.query_one("#bulk-local-move-details", Static).content)
            assert all(str(path / name) in details for path in (source, target) for name in ("file", "folder"))
            await pilot.press("escape")
            assert (source / "file").exists() and (source / "folder").exists()
            assert set(left.marked) == {"file", "folder"}
            await pilot.click(left.query_one(".move-marked"))
            await app.workers.wait_for_complete()
            await pilot.pause()
            await pilot.click("#bulk-local-move-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert (target / "file").read_text() == "file"
            assert (target / "folder" / "child").read_text() == "child"
            assert not (source / "file").exists() and not (source / "folder").exists()
            assert not left.marked

    asyncio.run(exercise())


def test_bulk_local_move_rechecks_all_entries_before_any_move(tmp_path, monkeypatch):
    source, target = tmp_path / "source", tmp_path / "target"
    source.mkdir()
    target.mkdir()
    for name in ("a", "b"):
        (source / name).write_text(name)
    monkeypatch.setenv("HOME", str(source))

    async def exercise():
        app = DsyncApp(tmp_path / "state.sqlite3")
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.click("#browse")
            await app.workers.wait_for_complete()
            await pilot.pause()
            left, right = list(app.screen.query(DirectoryPane))
            right.query_one(".directory-path", Input).value = str(target)
            await pilot.click(right.query_one(".open"))
            await app.workers.wait_for_complete()
            await pilot.pause()
            for index in range(2):
                left.query_one(".directory-entries").highlighted = index
                await pilot.pause()
                await pilot.click(left.query_one(".mark-entry"))
                await pilot.pause(0.25)
            await pilot.click(left.query_one(".move-marked"))
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert not app.screen.query_one("#bulk-local-move-confirm").disabled
            (source / "b").write_text("changed")
            await pilot.click("#bulk-local-move-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            status = str(app.screen.query_one("#bulk-local-move-status", Static).content)
            assert "before moving any entries" in status and "changed since preview" in status
            assert (source / "a").exists() and (source / "b").exists()
            assert not (target / "a").exists()

    asyncio.run(exercise())


def test_bulk_local_move_stops_on_uncertain_failure_and_retains_marks(tmp_path, monkeypatch):
    source, target = tmp_path / "source", tmp_path / "target"
    source.mkdir()
    target.mkdir()
    for name in ("a", "b", "c"):
        (source / name).write_text(name)
    monkeypatch.setenv("HOME", str(source))

    def fail_after_second(registry_path, anchor, destination):
        result = move_local(registry_path, anchor, destination)
        if anchor.name == "b":
            raise CloneError("The move may have completed; check both paths.")
        return result

    monkeypatch.setattr("dsync.tui_bulk_local_transfer.move_local", fail_after_second)

    async def exercise():
        app = DsyncApp(tmp_path / "state.sqlite3")
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.click("#browse")
            await app.workers.wait_for_complete()
            await pilot.pause()
            left, right = list(app.screen.query(DirectoryPane))
            right.query_one(".directory-path", Input).value = str(target)
            await pilot.click(right.query_one(".open"))
            await app.workers.wait_for_complete()
            await pilot.pause()
            for index in range(3):
                left.query_one(".directory-entries").highlighted = index
                await pilot.pause()
                await pilot.click(left.query_one(".mark-entry"))
                await pilot.pause(0.25)
            await pilot.click(left.query_one(".move-marked"))
            await app.workers.wait_for_complete()
            await pilot.pause()
            await pilot.click("#bulk-local-move-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            status = str(app.screen.query_one("#bulk-local-move-status", Static).content)
            assert "Moved 1/3" in status and "stopped at b" in status and "may have completed" in status
            assert (target / "a").exists() and (target / "b").exists()
            assert (source / "c").exists() and not (target / "c").exists()
            await pilot.press("escape")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert set(left.marked) == {"b", "c"}
            await pilot.click(left.query_one(".clear-marks"))
            assert not left.marked

    asyncio.run(exercise())


def test_bulk_local_move_marks_survive_pages_and_refresh_but_not_navigation(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir()
    for index in range(251):
        (source / f"file-{index:03}").touch()
    monkeypatch.setenv("HOME", str(source))

    async def exercise():
        app = DsyncApp(tmp_path / "state.sqlite3")
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.click("#browse")
            await app.workers.wait_for_complete()
            await pilot.pause()
            left = list(app.screen.query(DirectoryPane))[0]
            await pilot.click(left.query_one(".mark-entry"))
            await pilot.click(left.query_one(".next"))
            await pilot.pause()
            await pilot.click(left.query_one(".mark-entry"))
            assert set(left.marked) == {"file-000", "file-250"}
            left.load_directory(source)
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert set(left.marked) == {"file-000", "file-250"}
            await pilot.click(left.query_one(".up"))
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert not left.marked

    asyncio.run(exercise())


def test_bulk_local_move_preflight_protects_destinations_and_symlink_aliases(tmp_path, monkeypatch):
    source, target = tmp_path / "source", tmp_path / "target"
    source.mkdir()
    target.mkdir()
    (source / "a").write_text("a")
    (source / "b").write_text("b")
    sources = tuple(rename_anchor(source, name) for name in ("a", "b"))
    destination = directory_anchor(target)
    (target / "b").write_text("keep")
    with pytest.raises(CloneError, match="Destination already exists"):
        _validate_batch(tmp_path / "state.sqlite3", sources, destination)
    assert (source / "a").exists() and (target / "b").read_text() == "keep"
    (target / "b").unlink()
    alias = tmp_path / "alias"
    alias.symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(CloneError, match="canonical paths"):
        _validate_batch(tmp_path / "state.sqlite3", (rename_anchor(alias / "source", "a"),), destination)
    other_device = replace(destination, device=destination.device + 1)
    monkeypatch.setattr("dsync.tui_local_move.directory_anchor", lambda root: other_device)
    _validate_batch(tmp_path / "state.sqlite3", sources, other_device)
    (source / "folder").mkdir()
    with pytest.raises(CloneError, match="across filesystems"):
        _validate_batch(tmp_path / "state.sqlite3", (rename_anchor(source, "folder"),), other_device)


def test_bulk_local_move_preflight_protects_clone_and_pending_sources(browser_copy_environment):
    registry_path, source, roots = browser_copy_environment
    target = source / "target"
    target.mkdir()
    (source / "ordinary").write_text("ordinary")
    (roots[0] / "clone").write_text("clone")
    with pytest.raises(CloneError, match="clone members"):
        _validate_batch(registry_path, (rename_anchor(roots[0], "clone"),), directory_anchor(target))
    with pytest.raises(CloneError, match="clone members"):
        _validate_batch(registry_path, (rename_anchor(source, "ordinary"),), directory_anchor(roots[0]))
    registry = CloneRegistry(registry_path)
    try:
        clone_copy.start_copy(registry, "Photos", 1, source / "photo.jpg", "photo.jpg")
    finally:
        registry.close()
    with pytest.raises(CloneError, match="pending copy references"):
        _validate_batch(registry_path, (rename_anchor(source, "ordinary"), rename_anchor(source, "photo.jpg")),
                        directory_anchor(target))
    assert (source / "ordinary").exists() and (source / "photo.jpg").exists()
    assert not (target / "ordinary").exists()


def test_bulk_local_move_preflight_protects_registry(tmp_path):
    registry_path = tmp_path / "state.sqlite3"
    registry = CloneRegistry(registry_path)
    clone_copy._schema(registry)
    registry.close()
    target = tmp_path / "target"
    target.mkdir()
    with pytest.raises(CloneError, match="registry"):
        _validate_batch(registry_path, (rename_anchor(tmp_path, registry_path.name),), directory_anchor(target))
    assert registry_path.exists()


async def open_marked_local_copy(app, pilot, target, names):
    await pilot.click("#browse")
    await app.workers.wait_for_complete()
    await pilot.pause()
    left, right = list(app.screen.query(DirectoryPane))
    right.query_one(".directory-path", Input).value = str(target)
    await pilot.click(right.query_one(".open"))
    await app.workers.wait_for_complete()
    await pilot.pause()
    for name in names:
        left.query_one(".directory-entries").highlighted = next(
            i for i, entry in enumerate(left.entries) if entry[0] == name
        )
        await pilot.pause()
        await pilot.click(left.query_one(".mark-entry"))
        await pilot.pause(0.25)
    await pilot.click(left.query_one(".copy-marked"))
    await app.workers.wait_for_complete()
    await pilot.pause()
    assert isinstance(app.screen, BulkLocalCopyScreen)
    return left, right


@pytest.mark.parametrize("size", [(80, 24), (120, 40)])
@pytest.mark.parametrize("kind", ["files", "directories"])
def test_browser_bulk_local_copy_requires_confirmation_and_keeps_sources(tmp_path, monkeypatch, size, kind):
    source, target = tmp_path / "source", tmp_path / "target"
    source.mkdir()
    target.mkdir()
    for name in ("a", "b"):
        if kind == "files":
            (source / name).write_text(name * 100)
        else:
            (source / name / "nested").mkdir(parents=True)
            (source / name / "nested" / "entry").write_text(name * 100)
    monkeypatch.setenv("HOME", str(source))

    async def exercise():
        app = DsyncApp(tmp_path / "state.sqlite3")
        async with app.run_test(size=size) as pilot:
            left, right = await open_marked_local_copy(app, pilot, target, ("a", "b"))
            details = str(app.screen.query_one("#bulk-local-copy-details", Static).content)
            assert all(str(path / name) in details for path in (source, target) for name in ("a", "b"))
            assert not app.screen.query_one("#bulk-local-copy-confirm").disabled
            await pilot.press("escape")
            assert not any(target.iterdir()) and set(left.marked) == {"a", "b"}
            await pilot.click(left.query_one(".copy-marked"))
            await app.workers.wait_for_complete()
            await pilot.pause()
            await pilot.click("#bulk-local-copy-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()
            for name in ("a", "b"):
                source_file = source / name if kind == "files" else source / name / "nested" / "entry"
                target_file = target / name if kind == "files" else target / name / "nested" / "entry"
                assert source_file.read_text() == target_file.read_text() == name * 100
            assert not left.marked
            assert {"a", "b"} <= {entry[0] for entry in right.entries}

    asyncio.run(exercise())


def test_browser_bulk_local_copy_across_filesystems(tmp_path, monkeypatch):
    shared = Path("/dev/shm")
    if not shared.is_dir() or not os.access(shared, os.W_OK) or shared.stat().st_dev == tmp_path.stat().st_dev:
        pytest.skip("No writable second filesystem available")
    source = tmp_path / "source"
    source.mkdir()
    for name in ("a", "b"):
        (source / name).write_bytes(name.encode())
    monkeypatch.setenv("HOME", str(source))

    async def exercise(target):
        app = DsyncApp(tmp_path / "state.sqlite3")
        async with app.run_test(size=(120, 40)) as pilot:
            await open_marked_local_copy(app, pilot, target, ("a", "b"))
            await pilot.click("#bulk-local-copy-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            for name in ("a", "b"):
                assert (source / name).read_bytes() == (target / name).read_bytes() == name.encode()

    with tempfile.TemporaryDirectory(prefix="dsync-test-", dir=shared) as directory:
        asyncio.run(exercise(Path(directory)))


def test_bulk_local_copy_rechecks_all_sources_before_writing(tmp_path, monkeypatch):
    source, target = tmp_path / "source", tmp_path / "target"
    source.mkdir()
    target.mkdir()
    for name in ("a", "b"):
        (source / name).write_text(name)
    monkeypatch.setenv("HOME", str(source))

    async def exercise():
        app = DsyncApp(tmp_path / "state.sqlite3")
        async with app.run_test(size=(120, 40)) as pilot:
            left, _ = await open_marked_local_copy(app, pilot, target, ("a", "b"))
            (source / "b").write_text("changed")
            await pilot.click("#bulk-local-copy-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            status = str(app.screen.query_one("#bulk-local-copy-status", Static).content)
            assert "before copying any entries" in status and "changed since preview" in status
            assert not any(target.iterdir()) and set(left.marked) == {"a", "b"}

    asyncio.run(exercise())


def test_bulk_local_copy_stops_after_failure_and_preserves_partial_details(tmp_path, monkeypatch):
    source, target = tmp_path / "source", tmp_path / "target"
    source.mkdir()
    target.mkdir()
    for name in ("a", "b", "c"):
        (source / name).write_text(name)
    monkeypatch.setenv("HOME", str(source))
    partial = target / ".dsync-local-copy-test.partial"

    def fail_second(registry_path, anchor, destination, progress):
        if anchor.name == "b":
            partial.write_text("partial")
            raise CloneError(f"The source was retained. A partial may remain; check {partial}.")
        return copy_local(registry_path, anchor, destination, progress)

    monkeypatch.setattr("dsync.tui_bulk_local_transfer.copy_local", fail_second)

    async def exercise():
        app = DsyncApp(tmp_path / "state.sqlite3")
        async with app.run_test(size=(120, 40)) as pilot:
            left, _ = await open_marked_local_copy(app, pilot, target, ("a", "b", "c"))
            await pilot.click("#bulk-local-copy-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            status = str(app.screen.query_one("#bulk-local-copy-status", Static).content)
            assert "Copied 1/3" in status and "stopped at b" in status and str(partial) in status
            assert (target / "a").read_text() == "a" and partial.read_text() == "partial"
            assert not (target / "c").exists()
            assert all((source / name).exists() for name in ("a", "b", "c"))
            await pilot.press("escape")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert set(left.marked) == {"b", "c"}

    asyncio.run(exercise())


def test_bulk_local_copy_preflight_rejects_directory_collision_and_protected_paths(browser_copy_environment):
    registry_path, source, roots = browser_copy_environment
    target = source / "target"
    target.mkdir()
    (source / "directory").mkdir()
    (source / "directory-2").mkdir()
    ordinary = rename_anchor(source, "photo.jpg")
    destination = directory_anchor(target)
    with pytest.raises(CloneError, match="not a mixture"):
        _validate_batch(registry_path, (ordinary, rename_anchor(source, "directory")), destination, copying=True)
    _validate_batch(
        registry_path,
        (rename_anchor(source, "directory"), rename_anchor(source, "directory-2")),
        destination,
        copying=True,
    )
    (target / "photo.jpg").write_text("keep")
    with pytest.raises(CloneError, match="Destination already exists"):
        _validate_batch(registry_path, (ordinary,), destination, copying=True)
    (target / "photo.jpg").unlink()
    with pytest.raises(CloneError, match="clone members"):
        _validate_batch(registry_path, (ordinary,), directory_anchor(roots[0]), copying=True)
    registry = CloneRegistry(registry_path)
    try:
        clone_copy.start_copy(registry, "Photos", 1, source / "photo.jpg", "photo.jpg")
    finally:
        registry.close()
    with pytest.raises(CloneError, match="pending copy references"):
        _validate_batch(registry_path, (ordinary,), destination, copying=True)
    assert (source / "photo.jpg").read_bytes() == b"photo data"
    assert not (target / "photo.jpg").exists()


@pytest.fixture
def browser_move_environment(tmp_path, monkeypatch):
    registry_path = tmp_path / "state.sqlite3"
    registry = CloneRegistry(registry_path)
    registry.create("Photos")
    roots = [tmp_path / "a", tmp_path / "b"]
    for root in roots:
        root.mkdir()
        (root / "destination").mkdir()
        (root / "photo.jpg").write_bytes(b"photo data")
        initialize(root, root.name)
        registry.add_member("Photos", root, root)
    registry.close()
    monkeypatch.setenv("HOME", str(roots[0]))
    return registry_path, roots


async def open_browser_move(app, pilot, destination):
    await pilot.click("#browse")
    await app.workers.wait_for_complete()
    await pilot.pause()
    source, target = list(app.screen.query(DirectoryPane))
    assert source.query_one(".directory-entries").region.height > 0
    assert target.query_one(".directory-entries").region.height > 0
    target.query_one(".directory-path", Input).value = str(destination)
    await pilot.click(target.query_one(".open"))
    await app.workers.wait_for_complete()
    await pilot.pause()
    index = next(i for i, entry in enumerate(source.entries) if entry[0] == "photo.jpg")
    source.query_one(".directory-entries").highlighted = index
    await pilot.pause()
    await pilot.click(source.query_one(".move-to-other"))
    assert isinstance(app.screen, CloneMoveScreen)
    return source, target


@pytest.mark.parametrize("size", [(80, 24), (120, 40)])
def test_browser_move_previews_then_queues_targets(browser_move_environment, size):
    registry_path, roots = browser_move_environment

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=size) as pilot:
            source, target = await open_browser_move(app, pilot, roots[0] / "destination")
            details = str(app.screen.query_one("#clone-move-details", Static).content)
            assert "moved, not copied" in details and "later confirmation" in details
            assert (roots[0] / "photo.jpg").exists()
            await pilot.press("escape")
            assert (roots[0] / "photo.jpg").exists()
            await pilot.pause(0.25)
            await pilot.click(source.query_one(".move-to-other"))
            await pilot.click("#clone-move-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert (roots[0] / "destination" / "photo.jpg").read_bytes() == b"photo data"
            assert not (roots[0] / "photo.jpg").exists()
            assert (roots[1] / "photo.jpg").exists()
            assert not (roots[1] / "destination" / "photo.jpg").exists()
            assert all(entry[0] != "photo.jpg" for entry in source.entries)
            assert any(entry[0] == "photo.jpg" for entry in target.entries)

    asyncio.run(exercise())
    registry = CloneRegistry(registry_path)
    try:
        jobs = clone_rename.renames(registry)
        assert len(jobs) == 1 and jobs[0]["status"] == "queued"
        assert all(target["status"] == "pending" for target in clone_rename.targets(registry, jobs[0]["id"]))
    finally:
        registry.close()


@pytest.mark.parametrize("case", ["other-member", "existing-destination", "same-directory"])
def test_browser_move_rejects_invalid_destination(browser_move_environment, case):
    registry_path, roots = browser_move_environment
    destination = roots[1] / "destination" if case == "other-member" else roots[0] / "destination"
    if case == "existing-destination":
        (destination / "photo.jpg").write_bytes(b"keep")
    if case == "same-directory":
        destination = roots[0]

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_browser_move(app, pilot, destination)
            assert app.screen.query_one("#clone-move-confirm").disabled
            details = str(app.screen.query_one("#clone-move-details", Static).content)
            assert ("same accessible clone member" if case == "other-member" else
                    "already exists" if case == "existing-destination" else "must differ") in details
            assert (roots[0] / "photo.jpg").read_bytes() == b"photo data"

    asyncio.run(exercise())
    if case == "existing-destination":
        assert (destination / "photo.jpg").read_bytes() == b"keep"


@pytest.mark.parametrize("change", ["source", "destination", "members"])
def test_browser_move_rechecks_preview_before_starting(browser_move_environment, tmp_path, change):
    registry_path, roots = browser_move_environment

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_browser_move(app, pilot, roots[0] / "destination")
            if change == "source":
                (roots[0] / "photo.jpg").write_bytes(b"changed")
            elif change == "destination":
                (roots[0] / "destination").rename(roots[0] / "former")
                (roots[0] / "destination").mkdir()
            else:
                root = tmp_path / "c"
                root.mkdir()
                initialize(root, root.name)
                registry = CloneRegistry(registry_path)
                registry.add_member("Photos", root, root)
                registry.close()
            await pilot.click("#clone-move-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert "changed" in str(app.screen.query_one("#clone-move-status", Static).content)
            assert (roots[0] / "photo.jpg").exists()
            assert not (roots[0] / "destination" / "photo.jpg").exists()

    asyncio.run(exercise())
    registry = CloneRegistry(registry_path)
    try:
        assert clone_rename.renames(registry) == []
    finally:
        registry.close()


def test_browser_move_reports_journal_and_supports_resume(browser_move_environment, monkeypatch):
    registry_path, roots = browser_move_environment
    finish = clone_rename.finish_file_rename

    def interrupt(*args, **kwargs):
        raise CloneError("simulated failure")

    monkeypatch.setattr(clone_rename, "finish_file_rename", interrupt)

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_browser_move(app, pilot, roots[0] / "destination")
            await pilot.click("#clone-move-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            message = str(app.screen.query_one("#clone-move-status", Static).content)
            assert "simulated failure" in message and "rename-resume" in message
            assert (roots[0] / "photo.jpg").exists()

    asyncio.run(exercise())
    registry = CloneRegistry(registry_path)
    try:
        jobs = clone_rename.renames(registry)
        assert len(jobs) == 1 and jobs[0]["status"] == "local_pending"
        move_id = jobs[0]["id"]
    finally:
        registry.close()
    monkeypatch.setattr(clone_rename, "finish_file_rename", finish)
    monkeypatch.setattr("dsync.cli._registry", lambda: CloneRegistry(registry_path))
    resumed = CliRunner().invoke(cli_app, ["clones", "rename-resume", move_id], input="y\n")
    assert resumed.exit_code == 0, resumed.output
    assert (roots[0] / "destination" / "photo.jpg").read_bytes() == b"photo data"
    assert (roots[1] / "photo.jpg").exists()


def test_browser_clone_rename_previews_then_queues_targets(tmp_path):
    registry_path = tmp_path / "state.sqlite3"
    registry = CloneRegistry(registry_path)
    registry.create("Photos")
    roots = [tmp_path / "a", tmp_path / "b"]
    for root in roots:
        root.mkdir()
        initialize(root, root.name)
        registry.add_member("Photos", root, root)
        (root / "old.jpg").write_bytes(b"photo data")
    registry.close()

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.click("#browse")
            await app.workers.wait_for_complete()
            await pilot.pause()
            pane = list(app.screen.query(DirectoryPane))[1]
            index = next(i for i, entry in enumerate(pane.entries) if entry[0] == "old.jpg")
            pane.query_one(".directory-entries").highlighted = index
            await pilot.pause()
            await pilot.click(pane.query_one(".clone-rename-entry"))
            assert isinstance(app.screen, CloneRenameScreen)
            app.screen.query_one("#clone-rename-name", Input).value = "new.jpg"
            await pilot.click("#clone-rename-preview-button")
            assert "later confirmation" in str(app.screen.query_one("#clone-rename-preview", Static).content)
            assert (roots[0] / "old.jpg").exists()
            await pilot.press("escape")
            assert (roots[0] / "old.jpg").exists()
            await pilot.pause(0.25)
            await pilot.click(pane.query_one(".clone-rename-entry"))
            app.screen.query_one("#clone-rename-name", Input).value = "new.jpg"
            await pilot.click("#clone-rename-preview-button")
            await pilot.click("#clone-rename-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert (roots[0] / "new.jpg").read_bytes() == b"photo data"
            assert (roots[1] / "old.jpg").exists()
            assert not (roots[1] / "new.jpg").exists()

    asyncio.run(exercise())
    registry = CloneRegistry(registry_path)
    assert clone_rename.renames(registry)[0]["status"] == "queued"
    assert clone_rename.targets(registry, clone_rename.renames(registry)[0]["id"])[0]["status"] == "pending"
    registry.close()


@pytest.mark.parametrize("size", [(80, 24), (120, 40)])
def test_browser_quarantine_and_restore_only_selected_copy(browser_move_environment, size, tmp_path):
    registry_path, roots = browser_move_environment

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=size) as pilot:
            await pilot.click("#browse")
            await app.workers.wait_for_complete()
            await pilot.pause()
            pane = list(app.screen.query(DirectoryPane))[0]
            pane.query_one(".directory-entries").highlighted = next(
                i for i, entry in enumerate(pane.entries) if entry[0] == "photo.jpg"
            )
            await pilot.pause()
            await pilot.click(pane.query_one(".quarantine-entry"))
            assert isinstance(app.screen, CloneQuarantineScreen)
            assert "does not delete" in str(app.screen.query_one("#quarantine-warning", Static).content)
            assert str(roots[0] / "photo.jpg") in str(app.screen.query_one("#quarantine-details", Static).content)
            assert (roots[0] / "photo.jpg").exists()
            await pilot.press("escape")
            assert (roots[0] / "photo.jpg").exists()
            await pilot.click(pane.query_one(".quarantine-entry"))
            await pilot.click("#quarantine-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            hidden = next(path for path in roots[0].iterdir() if original_name(path.name) == "photo.jpg")
            assert hidden.read_bytes() == b"photo data"
            assert (roots[1] / "photo.jpg").read_bytes() == b"photo data"
            assert not (roots[0] / "photo.jpg").exists()
            roots[1].rename(tmp_path / "offline")
            pane.query_one(".directory-entries").highlighted = next(
                i for i, entry in enumerate(pane.entries) if entry[0] == hidden.name
            )
            await pilot.pause()
            assert str(pane.query_one(".quarantine-entry").label) == "Restore"
            await pilot.click(pane.query_one(".quarantine-entry"))
            await pilot.click("#quarantine-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert (roots[0] / "photo.jpg").read_bytes() == b"photo data"
            assert not hidden.exists()

    asyncio.run(exercise())
    registry = CloneRegistry(registry_path)
    try:
        assert clone_rename.renames(registry) == []
        assert clone_queue.jobs(registry) == []
    finally:
        registry.close()


async def open_clone_quarantine_job(app, pilot):
    await pilot.click("#browse")
    await app.workers.wait_for_complete()
    await pilot.pause()
    pane = list(app.screen.query(DirectoryPane))[0]
    pane.query_one(".directory-entries").highlighted = next(
        i for i, entry in enumerate(pane.entries) if entry[0] == "photo.jpg"
    )
    await pilot.pause()
    await pilot.click(pane.query_one(".quarantine-clones"))
    assert isinstance(app.screen, CloneRenameScreen)
    assert app.screen.query_one("#clone-rename-name", Input).disabled
    await pilot.click("#clone-rename-preview-button")
    assert app.screen.preview is not None
    return pane


@pytest.mark.parametrize("size", [(80, 24), (120, 40)])
def test_clone_quarantine_job_requires_separate_target_confirmation(browser_move_environment, size):
    registry_path, roots = browser_move_environment

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=size) as pilot:
            pane = await open_clone_quarantine_job(app, pilot)
            preview = str(app.screen.query_one("#clone-rename-preview", Static).content)
            assert "No file is deleted" in preview and "separate confirmation" in preview
            assert (roots[0] / "photo.jpg").exists() and (roots[1] / "photo.jpg").exists()
            await pilot.press("escape")
            await pilot.pause(0.25)
            await pilot.click(pane.query_one(".quarantine-clones"))
            await pilot.click("#clone-rename-preview-button")
            name = app.screen.preview.new_name
            assert original_name(name) == "photo.jpg"
            button = app.screen.query_one("#clone-rename-confirm")
            assert button.region.bottom <= size[1], button.region
            assert await pilot.click("#clone-rename-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert (roots[0] / name).read_bytes() == b"photo data"
            assert not (roots[0] / "photo.jpg").exists()
            assert (roots[1] / "photo.jpg").exists() and not (roots[1] / name).exists()
            await pilot.press("escape")
            await pilot.click("#rename-jobs")
            await app.workers.wait_for_complete()
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()
            await pilot.click("#rename-jobs-apply")
            await pilot.press("escape")
            assert (roots[1] / "photo.jpg").exists() and not (roots[1] / name).exists()
            await pilot.click("#rename-jobs-apply")
            await pilot.click("#rename-job-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert (roots[1] / name).read_bytes() == b"photo data"
            assert not (roots[1] / "photo.jpg").exists()

    asyncio.run(exercise())


def test_clone_quarantine_job_rechecks_selection_before_journaling(browser_move_environment):
    registry_path, roots = browser_move_environment

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_clone_quarantine_job(app, pilot)
            (roots[0] / "photo.jpg").write_bytes(b"changed")
            await pilot.click("#clone-rename-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert "changed" in str(app.screen.query_one("#clone-rename-preview", Static).content)
            assert app.screen.query_one("#clone-rename-name", Input).disabled
            assert (roots[0] / "photo.jpg").read_bytes() == b"changed"
            assert (roots[1] / "photo.jpg").read_bytes() == b"photo data"

    asyncio.run(exercise())
    registry = CloneRegistry(registry_path)
    try:
        assert not clone_rename.renames(registry)
    finally:
        registry.close()


def test_clone_quarantine_job_refuses_changed_target(browser_move_environment):
    registry_path, roots = browser_move_environment

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_clone_quarantine_job(app, pilot)
            name = app.screen.preview.new_name
            await pilot.click("#clone-rename-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            return name

    name = asyncio.run(exercise())
    (roots[1] / "photo.jpg").write_bytes(b"different")
    registry = CloneRegistry(registry_path)
    try:
        job = clone_rename.renames(registry)[0]
        with pytest.raises(CloneError, match="contents differ"):
            clone_rename.apply_file_rename(registry, job["id"])
        assert clone_rename.targets(registry, job["id"])[0]["status"] == "pending"
    finally:
        registry.close()
    assert (roots[1] / "photo.jpg").read_bytes() == b"different"
    assert not (roots[1] / name).exists()


def test_clone_quarantine_job_can_resume_interrupted_source(browser_move_environment, monkeypatch):
    registry_path, roots = browser_move_environment
    rename_one = clone_rename._rename_one

    def interrupt(*args, **kwargs):
        rename_one(*args, **kwargs)
        raise CloneError("simulated interruption")

    monkeypatch.setattr(clone_rename, "_rename_one", interrupt)

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_clone_quarantine_job(app, pilot)
            name = app.screen.preview.new_name
            await pilot.click("#clone-rename-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert "Journaled job" in str(app.screen.query_one("#clone-rename-preview", Static).content)
            job_id = app.screen.rename_id
            assert job_id and (roots[0] / name).exists() and not (roots[0] / "photo.jpg").exists()
            return name, job_id

    name, job_id = asyncio.run(exercise())
    monkeypatch.setattr(clone_rename, "_rename_one", rename_one)
    registry = CloneRegistry(registry_path)
    try:
        assert clone_rename.describe_rename(registry, job_id)["status"] == "local_pending"
        clone_rename.finish_file_rename(registry, job_id)
        assert clone_rename.targets(registry, job_id)[0]["status"] == "pending"
    finally:
        registry.close()
    assert (roots[0] / name).read_bytes() == b"photo data"
    assert (roots[1] / "photo.jpg").exists()


def test_clone_quarantine_job_keeps_offline_target_pending(browser_move_environment, tmp_path):
    registry_path, roots = browser_move_environment

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_clone_quarantine_job(app, pilot)
            name = app.screen.preview.new_name
            await pilot.click("#clone-rename-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            return name

    name = asyncio.run(exercise())
    offline = tmp_path / "offline"
    roots[1].rename(offline)
    registry = CloneRegistry(registry_path)
    try:
        job_id = clone_rename.renames(registry)[0]["id"]
        assert clone_rename.apply_file_rename(registry, job_id) == 1
        assert (offline / "photo.jpg").exists()
        offline.rename(roots[1])
        assert clone_rename.apply_file_rename(registry, job_id) == 0
    finally:
        registry.close()
    assert (roots[1] / name).read_bytes() == b"photo data"


def make_quarantined_clones(roots):
    name = ".dsync-quarantine-" + "a" * 32 + "--photo.jpg"
    for root in roots:
        (root / "photo.jpg").rename(root / name)
    return name


async def open_clone_restore_job(app, pilot, name):
    await pilot.click("#browse")
    await app.workers.wait_for_complete()
    await pilot.pause()
    pane = list(app.screen.query(DirectoryPane))[0]
    pane.query_one(".directory-entries").highlighted = next(
        i for i, entry in enumerate(pane.entries) if entry[0] == name
    )
    await pilot.pause()
    button = pane.query_one(".quarantine-clones")
    assert str(button.label) == "Restore clones"
    await pilot.click(button)
    assert isinstance(app.screen, CloneRenameScreen)
    assert app.screen.query_one("#clone-rename-name", Input).disabled
    await pilot.click("#clone-rename-preview-button")
    await pilot.pause()
    return pane


@pytest.mark.parametrize("size", [(80, 24), (120, 40)])
def test_clone_restore_job_requires_separate_target_confirmation(browser_move_environment, size):
    registry_path, roots = browser_move_environment
    name = make_quarantined_clones(roots)

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=size) as pilot:
            pane = await open_clone_restore_job(app, pilot, name)
            preview = str(app.screen.query_one("#clone-rename-preview", Static).content)
            assert "exact quarantine name" in preview and "separate confirmation" in preview
            assert app.screen.preview.new_name == "photo.jpg"
            await pilot.press("escape")
            assert all((root / name).exists() and not (root / "photo.jpg").exists() for root in roots)
            await pilot.pause(0.25)
            await pilot.click(pane.query_one(".quarantine-clones"))
            await pilot.click("#clone-rename-preview-button")
            assert await pilot.click("#clone-rename-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert (roots[0] / "photo.jpg").read_bytes() == b"photo data"
            assert not (roots[0] / name).exists()
            assert (roots[1] / name).exists() and not (roots[1] / "photo.jpg").exists()
            await pilot.press("escape")
            await pilot.click("#rename-jobs")
            await app.workers.wait_for_complete()
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()
            await pilot.click("#rename-jobs-apply")
            await pilot.press("escape")
            assert (roots[1] / name).exists() and not (roots[1] / "photo.jpg").exists()
            await pilot.click("#rename-jobs-apply")
            await pilot.click("#rename-job-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert all((root / "photo.jpg").read_bytes() == b"photo data" for root in roots)
            assert all(not (root / name).exists() for root in roots)

    asyncio.run(exercise())


def test_clone_restore_job_never_overwrites_existing_target(browser_move_environment):
    registry_path, roots = browser_move_environment
    name = make_quarantined_clones(roots)
    (roots[1] / "photo.jpg").write_bytes(b"newer")

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_clone_restore_job(app, pilot, name)
            await pilot.click("#clone-rename-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()

    asyncio.run(exercise())
    registry = CloneRegistry(registry_path)
    try:
        job_id = clone_rename.renames(registry)[0]["id"]
        with pytest.raises(CloneError, match="Both names exist"):
            clone_rename.apply_file_rename(registry, job_id)
        assert clone_rename.targets(registry, job_id)[0]["status"] == "pending"
    finally:
        registry.close()
    assert (roots[1] / "photo.jpg").read_bytes() == b"newer"
    assert (roots[1] / name).read_bytes() == b"photo data"


def test_clone_restore_job_rejects_existing_local_original(browser_move_environment):
    registry_path, roots = browser_move_environment
    name = make_quarantined_clones(roots)
    (roots[0] / "photo.jpg").write_bytes(b"newer")

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(80, 24)) as pilot:
            await open_clone_restore_job(app, pilot, name)
            assert "Destination already exists" in str(app.screen.query_one("#clone-rename-preview", Static).content)
            assert app.screen.query_one("#clone-rename-confirm").disabled
            assert (roots[0] / "photo.jpg").read_bytes() == b"newer"
            assert (roots[0] / name).read_bytes() == b"photo data"

    asyncio.run(exercise())


def test_clone_restore_job_does_not_guess_other_quarantine_names(browser_move_environment):
    registry_path, roots = browser_move_environment
    name = make_quarantined_clones(roots)
    different_name = ".dsync-quarantine-" + "b" * 32 + "--photo.jpg"
    (roots[1] / name).rename(roots[1] / different_name)

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_clone_restore_job(app, pilot, name)
            await pilot.click("#clone-rename-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()

    asyncio.run(exercise())
    registry = CloneRegistry(registry_path)
    try:
        job_id = clone_rename.renames(registry)[0]["id"]
        assert clone_rename.apply_file_rename(registry, job_id) == 1
        assert clone_rename.targets(registry, job_id)[0]["status"] == "pending"
    finally:
        registry.close()
    assert (roots[1] / different_name).read_bytes() == b"photo data"
    assert not (roots[1] / "photo.jpg").exists()


def test_clone_restore_job_accepts_completed_quarantine(browser_move_environment):
    registry_path, roots = browser_move_environment
    name = ".dsync-quarantine-" + "a" * 32 + "--photo.jpg"
    registry = CloneRegistry(registry_path)
    try:
        quarantine_id = clone_rename.start_file_rename(registry, "Photos", 1, "photo.jpg", name)
        clone_rename.finish_file_rename(registry, quarantine_id)
        assert clone_rename.apply_file_rename(registry, quarantine_id) == 0
    finally:
        registry.close()

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_clone_restore_job(app, pilot, name)
            await pilot.click("#clone-rename-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()

    asyncio.run(exercise())
    registry = CloneRegistry(registry_path)
    try:
        jobs = clone_rename.renames(registry)
        restore = next(job for job in jobs if job["id"] != quarantine_id)
        assert clone_rename.apply_file_rename(registry, restore["id"]) == 0
    finally:
        registry.close()
    assert all((root / "photo.jpg").read_bytes() == b"photo data" for root in roots)


def test_clone_restore_job_refuses_pending_quarantine(browser_move_environment):
    registry_path, roots = browser_move_environment
    name = ".dsync-quarantine-" + "a" * 32 + "--photo.jpg"
    registry = CloneRegistry(registry_path)
    try:
        job_id = clone_rename.start_file_rename(registry, "Photos", 1, "photo.jpg", name)
        clone_rename.finish_file_rename(registry, job_id)
    finally:
        registry.close()

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_clone_restore_job(app, pilot, name)
            assert "pending rename" in str(app.screen.query_one("#clone-rename-preview", Static).content)
            assert app.screen.query_one("#clone-rename-confirm").disabled
            assert (roots[0] / name).exists() and (roots[1] / "photo.jpg").exists()

    asyncio.run(exercise())


def test_clone_restore_job_resumes_interrupted_source(browser_move_environment, monkeypatch):
    registry_path, roots = browser_move_environment
    name = make_quarantined_clones(roots)
    rename_one = clone_rename._rename_one

    def interrupt(*args, **kwargs):
        rename_one(*args, **kwargs)
        raise CloneError("simulated interruption")

    monkeypatch.setattr(clone_rename, "_rename_one", interrupt)

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_clone_restore_job(app, pilot, name)
            await pilot.click("#clone-rename-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert "Journaled job" in str(app.screen.query_one("#clone-rename-preview", Static).content)
            job_id = app.screen.rename_id
            assert job_id and (roots[0] / "photo.jpg").exists()
            return job_id

    job_id = asyncio.run(exercise())
    monkeypatch.setattr(clone_rename, "_rename_one", rename_one)
    registry = CloneRegistry(registry_path)
    try:
        assert clone_rename.describe_rename(registry, job_id)["status"] == "local_pending"
        clone_rename.finish_file_rename(registry, job_id)
        assert clone_rename.targets(registry, job_id)[0]["status"] == "pending"
    finally:
        registry.close()
    assert (roots[0] / "photo.jpg").read_bytes() == b"photo data"
    assert (roots[1] / name).exists()


@pytest.mark.parametrize("change", ["source", "symlink", "destination", "pending"])
def test_quarantine_rechecks_before_changing_file(browser_move_environment, change):
    registry_path, roots = browser_move_environment
    registry = CloneRegistry(registry_path)
    try:
        anchor = rename_anchor(roots[0], "photo.jpg")
        name = quarantine_name(anchor)
        preview = _preview(registry, "Photos", anchor, name)
        if change == "source":
            (roots[0] / "photo.jpg").write_bytes(b"changed")
        elif change == "symlink":
            (roots[0] / "photo.jpg").unlink()
            (roots[0] / "photo.jpg").symlink_to(roots[1] / "photo.jpg")
        elif change == "destination":
            (roots[0] / name).write_bytes(b"keep")
        else:
            clone_queue.add_file(registry, "Photos", 1, "photo.jpg")
        with clone_queue.job_lock(registry), pytest.raises(CloneError):
            _rename_local_clone(registry, "Photos", anchor, preview, lambda: None)
        assert (roots[0] / "photo.jpg").exists()
        if change == "destination":
            assert (roots[0] / name).read_bytes() == b"keep"
        if change == "symlink":
            assert (roots[1] / "photo.jpg").read_bytes() == b"photo data"
    finally:
        registry.close()


def test_quarantine_failure_after_rename_can_be_restored(browser_move_environment, monkeypatch):
    registry_path, roots = browser_move_environment
    registry = CloneRegistry(registry_path)
    anchor = rename_anchor(roots[0], "photo.jpg")
    name = quarantine_name(anchor)
    preview = _preview(registry, "Photos", anchor, name)
    fsync = os.fsync

    def fail_fsync(fd):
        raise OSError("simulated failure")

    try:
        monkeypatch.setattr("dsync.tui_clone_quarantine.os.fsync", fail_fsync)
        with clone_queue.job_lock(registry), pytest.raises(CloneError, match="may have completed"):
            _rename_local_clone(registry, "Photos", anchor, preview, lambda: None)
        assert (roots[0] / name).read_bytes() == b"photo data"
        monkeypatch.setattr("dsync.tui_clone_quarantine.os.fsync", fsync)
        anchor = rename_anchor(roots[0], name)
        assert original_name(name) == "photo.jpg"
        preview = _preview(registry, "Photos", anchor, "photo.jpg")
        with clone_queue.job_lock(registry):
            _rename_local_clone(registry, "Photos", anchor, preview, lambda: None)
        assert (roots[0] / "photo.jpg").read_bytes() == b"photo data"
    finally:
        registry.close()


def test_quarantine_refuses_long_names_and_invalid_restore_names(browser_move_environment):
    _, roots = browser_move_environment
    name = "a" * 230
    (roots[0] / name).write_text("contents")
    with pytest.raises(CloneError, match="too long"):
        quarantine_name(rename_anchor(roots[0], name))
    assert original_name(".dsync-quarantine-" + "0" * 32 + "--..") is None
    assert original_name(".dsync-quarantine-" + "0" * 32 + "--.dsync") is None


def test_restore_never_overwrites_a_recreated_original(browser_move_environment):
    registry_path, roots = browser_move_environment
    registry = CloneRegistry(registry_path)
    try:
        anchor = rename_anchor(roots[0], "photo.jpg")
        name = quarantine_name(anchor)
        preview = _preview(registry, "Photos", anchor, name)
        with clone_queue.job_lock(registry):
            _rename_local_clone(registry, "Photos", anchor, preview, lambda: None)
        (roots[0] / "photo.jpg").write_bytes(b"new original")
        with pytest.raises(CloneError, match="already exists"):
            _preview(registry, "Photos", rename_anchor(roots[0], name), "photo.jpg")
        assert (roots[0] / name).read_bytes() == b"photo data"
        assert (roots[0] / "photo.jpg").read_bytes() == b"new original"
    finally:
        registry.close()


def test_quarantine_cannot_rename_active_registry(tmp_path):
    roots = [tmp_path / "a", tmp_path / "b"]
    for root in roots:
        root.mkdir()
        initialize(root, root.name)
    registry = CloneRegistry(roots[0] / "state.sqlite3")
    try:
        registry.create("Photos")
        for root in roots:
            registry.add_member("Photos", root, root)
        clone_rename._schema(registry)
        anchor = rename_anchor(roots[0], "state.sqlite3")
        name = quarantine_name(anchor)
        with pytest.raises(CloneError, match="active dsync registry"):
            _preview(registry, "Photos", anchor, name)
        assert (roots[0] / "state.sqlite3").exists()
    finally:
        registry.close()


def quarantine_for_delete(registry, root):
    anchor = rename_anchor(root, "photo.jpg")
    name = quarantine_name(anchor)
    preview = _preview(registry, "Photos", anchor, name)
    with clone_queue.job_lock(registry):
        _rename_local_clone(registry, "Photos", anchor, preview, lambda: None)
    return name


@pytest.mark.parametrize("size", [(80, 24), (120, 40)])
def test_browser_permanent_delete_requires_confirmation_and_is_local(browser_move_environment, size):
    registry_path, roots = browser_move_environment
    registry = CloneRegistry(registry_path)
    try:
        name = quarantine_for_delete(registry, roots[0])
    finally:
        registry.close()

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=size) as pilot:
            await pilot.click("#browse")
            await app.workers.wait_for_complete()
            await pilot.pause()
            pane = list(app.screen.query(DirectoryPane))[0]
            pane.query_one(".directory-entries").highlighted = next(
                i for i, entry in enumerate(pane.entries) if entry[0] == name
            )
            await pilot.pause()
            await pilot.click(pane.query_one(".delete-entry"))
            assert isinstance(app.screen, CloneDeleteScreen)
            assert "IRREVERSIBLE" in str(app.screen.query_one("#delete-warning", Static).content)
            assert str(roots[0] / name) in str(app.screen.query_one("#delete-details", Static).content)
            assert app.screen.query_one("#delete-confirm").disabled
            app.screen.query_one("#delete-confirmation", Input).value = "delete"
            await pilot.pause()
            assert app.screen.query_one("#delete-confirm").disabled
            await pilot.press("escape")
            assert (roots[0] / name).read_bytes() == b"photo data"
            await pilot.click(pane.query_one(".delete-entry"))
            app.screen.query_one("#delete-confirmation", Input).value = "DELETE"
            await pilot.pause()
            await pilot.click("#delete-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert not (roots[0] / name).exists()
            assert not any(original_name(path.name) == "photo.jpg" for path in roots[0].iterdir())
            assert (roots[1] / "photo.jpg").read_bytes() == b"photo data"

    asyncio.run(exercise())
    registry = CloneRegistry(registry_path)
    try:
        assert clone_queue.jobs(registry) == []
        assert clone_rename.renames(registry) == []
    finally:
        registry.close()


@pytest.mark.parametrize("change", ["source", "pending", "pending-original", "destination"])
def test_permanent_delete_rejects_changes_before_staging(browser_move_environment, change):
    registry_path, roots = browser_move_environment
    registry = CloneRegistry(registry_path)
    try:
        name = quarantine_for_delete(registry, roots[0])
        anchor = rename_anchor(roots[0], name)
        stage = ".dsync-quarantine-" + "0" * 32 + "--photo.jpg"
        preview = _preview(registry, "Photos", anchor, stage)
        if change == "source":
            (roots[0] / name).write_bytes(b"changed")
        elif change == "pending":
            clone_queue.add_file(registry, "Photos", 1, name)
        elif change == "pending-original":
            clone_queue.add_file(registry, "Photos", 2, "photo.jpg")
        else:
            (roots[0] / stage).write_bytes(b"keep")
        with clone_queue.job_lock(registry), pytest.raises(CloneError, match="No deletion was attempted"):
            _delete_local(registry, "Photos", anchor, preview, lambda: None)
        assert (roots[0] / name).exists()
        if change == "destination":
            assert (roots[0] / stage).read_bytes() == b"keep"
    finally:
        registry.close()


@pytest.mark.parametrize("change", ["contents", "symlink"])
def test_permanent_delete_rejects_changed_staging_file(browser_move_environment, monkeypatch, change):
    registry_path, roots = browser_move_environment
    registry = CloneRegistry(registry_path)
    try:
        name = quarantine_for_delete(registry, roots[0])
        anchor = rename_anchor(roots[0], name)
        stage = ".dsync-quarantine-" + "0" * 32 + "--photo.jpg"
        preview = _preview(registry, "Photos", anchor, stage)

        def change_after_staging(*args):
            path = _rename_local_clone(*args)
            if change == "contents":
                path.write_bytes(b"changed")
            else:
                path.unlink()
                path.symlink_to(roots[1] / "photo.jpg")
            return path

        monkeypatch.setattr("dsync.tui_clone_delete._rename_local_clone", change_after_staging)
        with clone_queue.job_lock(registry), pytest.raises(CloneError, match="No deletion was attempted"):
            _delete_local(registry, "Photos", anchor, preview, lambda: None)
        if change == "contents":
            assert (roots[0] / stage).read_bytes() == b"changed"
        else:
            assert (roots[0] / stage).is_symlink()
            assert (roots[1] / "photo.jpg").read_bytes() == b"photo data"
    finally:
        registry.close()


def test_permanent_delete_staging_failure_leaves_restorable_copy(browser_move_environment, monkeypatch):
    registry_path, roots = browser_move_environment
    registry = CloneRegistry(registry_path)
    try:
        name = quarantine_for_delete(registry, roots[0])
        anchor = rename_anchor(roots[0], name)
        stage = ".dsync-quarantine-" + "0" * 32 + "--photo.jpg"
        preview = _preview(registry, "Photos", anchor, stage)

        def interrupt_after_staging(*args):
            _rename_local_clone(*args)
            raise CloneError("simulated interruption")

        monkeypatch.setattr("dsync.tui_clone_delete._rename_local_clone", interrupt_after_staging)
        with clone_queue.job_lock(registry), pytest.raises(CloneError, match="No deletion was attempted"):
            _delete_local(registry, "Photos", anchor, preview, lambda: None)
        assert not (roots[0] / name).exists()
        assert (roots[0] / stage).read_bytes() == b"photo data"
        anchor = rename_anchor(roots[0], stage)
        restore = _preview(registry, "Photos", anchor, "photo.jpg")
        with clone_queue.job_lock(registry):
            _rename_local_clone(registry, "Photos", anchor, restore, lambda: None)
        assert (roots[0] / "photo.jpg").read_bytes() == b"photo data"
    finally:
        registry.close()


def test_browser_refreshes_after_interrupted_permanent_delete(browser_move_environment, monkeypatch):
    registry_path, roots = browser_move_environment
    registry = CloneRegistry(registry_path)
    try:
        name = quarantine_for_delete(registry, roots[0])
    finally:
        registry.close()

    def interrupt_after_staging(*args):
        _rename_local_clone(*args)
        raise CloneError("simulated interruption")

    monkeypatch.setattr("dsync.tui_clone_delete._rename_local_clone", interrupt_after_staging)

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.click("#browse")
            await app.workers.wait_for_complete()
            await pilot.pause()
            pane = list(app.screen.query(DirectoryPane))[0]
            pane.query_one(".directory-entries").highlighted = next(
                i for i, entry in enumerate(pane.entries) if entry[0] == name
            )
            await pilot.pause()
            await pilot.click(pane.query_one(".delete-entry"))
            stage = app.screen.staging_name
            app.screen.query_one("#delete-confirmation", Input).value = "DELETE"
            await pilot.pause()
            await pilot.click("#delete-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert "No deletion was attempted" in str(app.screen.query_one("#delete-status", Static).content)
            await pilot.click("#delete-cancel")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert any(entry[0] == stage for entry in pane.entries)
            assert all(entry[0] != name for entry in pane.entries)
            assert (roots[0] / stage).read_bytes() == b"photo data"

    asyncio.run(exercise())


def test_ordinary_file_delete_screen_only_allows_clone_queue(browser_move_environment):
    registry_path, roots = browser_move_environment
    screen = CloneDeleteScreen(registry_path, "Photos", rename_anchor(roots[0], "photo.jpg"))
    assert screen.ordinary


@pytest.mark.parametrize("size", [(80, 24), (120, 40)])
def test_browser_can_queue_clone_deletion_without_deleting(browser_move_environment, size):
    registry_path, roots = browser_move_environment
    name = ".dsync-quarantine-" + "a" * 32 + "--photo.jpg"
    for root in roots:
        (root / "photo.jpg").rename(root / name)

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=size) as pilot:
            await pilot.click("#browse")
            await app.workers.wait_for_complete()
            await pilot.pause()
            pane = list(app.screen.query(DirectoryPane))[0]
            pane.query_one(".directory-entries").highlighted = next(
                i for i, entry in enumerate(pane.entries) if entry[0] == name
            )
            await pilot.pause()
            await pilot.click(pane.query_one(".delete-entry"))
            assert isinstance(app.screen, CloneDeleteScreen)
            assert app.screen.query_one("#delete-queue").disabled
            app.screen.query_one("#delete-confirmation", Input).value = "QUEUE"
            await pilot.pause()
            assert app.screen.query_one("#delete-confirm").disabled
            await pilot.click("#delete-queue")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert all((root / name).read_bytes() == b"photo data" for root in roots)

    asyncio.run(exercise())
    from dsync import clone_delete
    registry = CloneRegistry(registry_path)
    try:
        assert len(clone_delete.deletions(registry)) == 1
    finally:
        registry.close()


@pytest.mark.parametrize("size", [(80, 24), (120, 40)])
def test_browser_can_queue_ordinary_file_deletion_without_deleting(browser_move_environment, size):
    registry_path, roots = browser_move_environment

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=size) as pilot:
            await pilot.click("#browse")
            await app.workers.wait_for_complete()
            await pilot.pause()
            pane = list(app.screen.query(DirectoryPane))[0]
            pane.query_one(".directory-entries").highlighted = next(
                i for i, entry in enumerate(pane.entries) if entry[0] == "photo.jpg"
            )
            await pilot.pause()
            assert not pane.query_one(".delete-entry").disabled
            await pilot.click(pane.query_one(".delete-entry"))
            screen = app.screen
            assert isinstance(screen, CloneDeleteScreen) and screen.ordinary
            assert screen.query_one("#delete-confirm").disabled
            screen.query_one("#delete-confirmation", Input).value = "DELETE"
            await pilot.pause()
            assert screen.query_one("#delete-confirm").disabled
            screen.query_one("#delete-confirmation", Input).value = "QUEUE"
            await pilot.pause()
            assert not screen.query_one("#delete-queue").disabled
            await pilot.click("#delete-queue")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert all((root / "photo.jpg").read_bytes() == b"photo data" for root in roots)
            return screen.queued_id

    job = asyncio.run(exercise())
    assert job is not None
    from dsync import clone_delete
    registry = CloneRegistry(registry_path)
    try:
        deletion = clone_delete.describe_deletion(registry, job)
        assert deletion["path"] == deletion["original_path"] == "photo.jpg"
        assert [row["status"] for row in clone_delete.targets(registry, job)] == ["pending"] * len(roots)
    finally:
        registry.close()


@pytest.mark.parametrize("size", [(80, 24), (120, 40)])
def test_bulk_clone_rename_queues_each_file_for_separate_target_confirmation(browser_move_environment, size):
    registry_path, roots = browser_move_environment
    for root in roots:
        (root / "second.jpg").write_bytes(b"second")

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=size) as pilot:
            await pilot.click("#browse")
            await app.workers.wait_for_complete()
            await pilot.pause()
            pane = list(app.screen.query(DirectoryPane))[0]
            for name in ("photo.jpg", "second.jpg"):
                pane.query_one(".directory-entries").highlighted = next(
                    i for i, entry in enumerate(pane.entries) if entry[0] == name
                )
                await pilot.pause()
                await pilot.click(pane.query_one(".mark-entry"))
                await pilot.pause(0.25)
            await pilot.click(pane.query_one(".rename-marked-clones"))
            assert isinstance(app.screen, BulkCloneRenameScreen)
            app.screen.query_one("#bulk-rename-prefix", Input).value = "new-"
            await pilot.click("#bulk-local-rename-preview")
            await app.workers.wait_for_complete()
            await pilot.pause()
            details = str(app.screen.query_one("#bulk-local-rename-details", Static).content)
            assert "new-photo.jpg" in details and "new-second.jpg" in details
            assert str(roots[1]) in details
            assert (roots[0] / "photo.jpg").exists()
            await pilot.click("#bulk-local-rename-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert (roots[0] / "new-photo.jpg").exists()
            assert (roots[0] / "new-second.jpg").exists()
            assert (roots[1] / "photo.jpg").exists() and (roots[1] / "second.jpg").exists()

    asyncio.run(exercise())
    registry = CloneRegistry(registry_path)
    try:
        jobs = clone_rename.renames(registry)
        assert len(jobs) == 2 and all(job["pending"] == 1 for job in jobs)
        for job in jobs:
            assert clone_rename.apply_file_rename(registry, job["id"]) == 0
        assert (roots[1] / "new-photo.jpg").exists() and (roots[1] / "new-second.jpg").exists()
    finally:
        registry.close()


def test_bulk_clone_rename_queues_directories_for_separate_confirmation(browser_move_environment):
    from dsync import clone_directory

    registry_path, roots = browser_move_environment
    for root in roots:
        for name in ("one", "two"):
            (root / name).mkdir()
            (root / name / "photo").write_text(name)

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.click("#browse")
            await app.workers.wait_for_complete()
            await pilot.pause()
            pane = list(app.screen.query(DirectoryPane))[0]
            for name in ("one", "two"):
                pane.query_one(".directory-entries").highlighted = next(
                    i for i, entry in enumerate(pane.entries) if entry[0] == name
                )
                await pilot.pause()
                await pilot.click(pane.query_one(".mark-entry"))
                await pilot.pause(0.25)
            assert set(pane.marked) == {"one", "two"}
            await pilot.click(pane.query_one(".rename-marked-clones"))
            screen = app.screen
            assert isinstance(screen, BulkCloneRenameScreen)
            assert screen.clone_directory_mode
            screen.query_one("#bulk-rename-prefix", Input).value = "new-"
            await pilot.click("#bulk-local-rename-preview")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert not screen.query_one("#bulk-local-rename-confirm").disabled
            assert "new-one" in str(screen.query_one("#bulk-local-rename-details", Static).content)
            assert (roots[0] / "one").exists()
            await pilot.click("#bulk-local-rename-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert (roots[0] / "new-one" / "photo").read_text() == "one"
            assert (roots[0] / "new-two" / "photo").read_text() == "two"
            assert (roots[1] / "one").exists() and (roots[1] / "two").exists()

    asyncio.run(exercise())
    registry = CloneRegistry(registry_path)
    try:
        jobs = clone_directory.directory_renames(registry)
        assert len(jobs) == 2 and all(job["pending"] == 1 for job in jobs)
        for job in jobs:
            assert clone_directory.apply_directory_move(registry, job["id"]) == 0
        assert (roots[1] / "new-one" / "photo").read_text() == "one"
        assert (roots[1] / "new-two" / "photo").read_text() == "two"
    finally:
        registry.close()


def test_bulk_clone_rename_refuses_mixed_file_and_directory(browser_move_environment):
    from dsync.tui_bulk_clone_rename import _preview_all

    registry_path, roots = browser_move_environment
    (roots[0] / "folder").mkdir()
    registry = CloneRegistry(registry_path)
    try:
        sources = (rename_anchor(roots[0], "photo.jpg"), rename_anchor(roots[0], "folder"))
        with pytest.raises(CloneError, match="not a mixture"):
            _preview_all(registry, "Photos", sources, "new-", "")
    finally:
        registry.close()


def test_bulk_clone_directory_rename_reports_interrupted_job(browser_move_environment, monkeypatch):
    from dsync import clone_directory

    registry_path, roots = browser_move_environment
    for root in roots:
        for name in ("one", "two"):
            (root / name).mkdir()
            (root / name / "photo").write_text(name)
    finish = clone_directory.finish_directory_move
    calls = 0

    def interrupt_second(registry, job_id, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise CloneError("simulated interruption")
        return finish(registry, job_id, **kwargs)

    monkeypatch.setattr(clone_directory, "finish_directory_move", interrupt_second)

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.click("#browse")
            await app.workers.wait_for_complete()
            await pilot.pause()
            pane = list(app.screen.query(DirectoryPane))[0]
            for name in ("one", "two"):
                pane.query_one(".directory-entries").highlighted = next(
                    i for i, entry in enumerate(pane.entries) if entry[0] == name
                )
                await pilot.pause()
                await pilot.click(pane.query_one(".mark-entry"))
                await pilot.pause(0.25)
            await pilot.click(pane.query_one(".rename-marked-clones"))
            app.screen.query_one("#bulk-rename-prefix", Input).value = "new-"
            await pilot.click("#bulk-local-rename-preview")
            await app.workers.wait_for_complete()
            await pilot.pause()
            await pilot.click("#bulk-local-rename-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            status = str(app.screen.query_one("#bulk-local-rename-status", Static).content)
            assert "Renamed 1/2" in status and "Directory moves" in status
            assert (roots[0] / "new-one" / "photo").read_text() == "one"
            assert (roots[0] / "two" / "photo").read_text() == "two"
            assert (roots[1] / "one").exists() and (roots[1] / "two").exists()

    asyncio.run(exercise())
    registry = CloneRegistry(registry_path)
    try:
        pending = [job for job in clone_directory.directory_renames(registry) if job["status"] == "local_pending"]
        assert len(pending) == 1
        finish(registry, pending[0]["id"])
        assert (roots[0] / "new-two" / "photo").read_text() == "two"
    finally:
        registry.close()


def test_bulk_clone_rename_reports_interrupted_journal(browser_move_environment, monkeypatch):
    registry_path, roots = browser_move_environment
    for root in roots:
        (root / "second.jpg").write_bytes(b"second")
    finish = clone_rename.finish_file_rename

    def interrupt(registry, rename_id, *args, **kwargs):
        if clone_rename.describe_rename(registry, rename_id)["old_path"] == "second.jpg":
            raise CloneError("test interruption")
        return finish(registry, rename_id, *args, **kwargs)

    monkeypatch.setattr(clone_rename, "finish_file_rename", interrupt)

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.click("#browse")
            await app.workers.wait_for_complete()
            await pilot.pause()
            pane = list(app.screen.query(DirectoryPane))[0]
            for name in ("photo.jpg", "second.jpg"):
                pane.query_one(".directory-entries").highlighted = next(
                    i for i, entry in enumerate(pane.entries) if entry[0] == name
                )
                await pilot.pause()
                await pilot.click(pane.query_one(".mark-entry"))
                await pilot.pause(0.25)
            await pilot.click(pane.query_one(".rename-marked-clones"))
            app.screen.query_one("#bulk-rename-prefix", Input).value = "new-"
            await pilot.click("#bulk-local-rename-preview")
            await app.workers.wait_for_complete()
            await pilot.pause()
            await pilot.click("#bulk-local-rename-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            status = str(app.screen.query_one("#bulk-local-rename-status", Static).content)
            assert "Renamed 1/2" in status and "journaled" in status
            assert app.screen.current_job in status
            assert (roots[0] / "new-photo.jpg").exists() and (roots[0] / "second.jpg").exists()
            assert (roots[1] / "photo.jpg").exists() and (roots[1] / "second.jpg").exists()
            await pilot.press("escape")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert set(pane.marked) == {"second.jpg"}

    asyncio.run(exercise())
    registry = CloneRegistry(registry_path)
    try:
        assert sorted(row["status"] for row in clone_rename.renames(registry)) == ["local_pending", "queued"]
    finally:
        registry.close()


@pytest.mark.parametrize("size", [(80, 24), (120, 40)])
def test_bulk_clone_move_queues_each_file_for_separate_target_confirmation(browser_move_environment, size):
    registry_path, roots = browser_move_environment
    for root in roots:
        (root / "second.jpg").write_bytes(b"second")

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=size) as pilot:
            await pilot.click("#browse")
            await app.workers.wait_for_complete()
            await pilot.pause()
            left, right = list(app.screen.query(DirectoryPane))
            right.query_one(".directory-path", Input).value = str(roots[0] / "destination")
            await pilot.click(right.query_one(".open"))
            await app.workers.wait_for_complete()
            await pilot.pause()
            for name in ("photo.jpg", "second.jpg"):
                left.query_one(".directory-entries").highlighted = next(
                    i for i, entry in enumerate(left.entries) if entry[0] == name
                )
                await pilot.pause()
                await pilot.click(left.query_one(".mark-entry"))
                await pilot.pause(0.25)
            await pilot.click(left.query_one(".move-marked-clones"))
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert isinstance(app.screen, BulkCloneMoveScreen)
            details = str(app.screen.query_one("#bulk-local-move-details", Static).content)
            assert "photo.jpg" in details and "second.jpg" in details and str(roots[1]) in details
            assert (roots[0] / "photo.jpg").exists()
            await pilot.click("#bulk-local-move-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert (roots[0] / "destination" / "photo.jpg").exists()
            assert (roots[0] / "destination" / "second.jpg").exists()
            assert (roots[1] / "photo.jpg").exists() and (roots[1] / "second.jpg").exists()

    asyncio.run(exercise())
    registry = CloneRegistry(registry_path)
    try:
        jobs = clone_rename.renames(registry)
        assert len(jobs) == 2 and all(job["pending"] == 1 for job in jobs)
        for job in jobs:
            assert clone_rename.apply_file_rename(registry, job["id"]) == 0
        assert (roots[1] / "destination" / "photo.jpg").exists()
        assert (roots[1] / "destination" / "second.jpg").exists()
    finally:
        registry.close()


def test_bulk_clone_move_reports_interrupted_journal(browser_move_environment, monkeypatch):
    registry_path, roots = browser_move_environment
    for root in roots:
        (root / "second.jpg").write_bytes(b"second")
    finish = clone_rename.finish_file_rename

    def interrupt(registry, rename_id, *args, **kwargs):
        if clone_rename.describe_rename(registry, rename_id)["old_path"] == "second.jpg":
            raise CloneError("test interruption")
        return finish(registry, rename_id, *args, **kwargs)

    monkeypatch.setattr(clone_rename, "finish_file_rename", interrupt)

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.click("#browse")
            await app.workers.wait_for_complete()
            await pilot.pause()
            left, right = list(app.screen.query(DirectoryPane))
            right.query_one(".directory-path", Input).value = str(roots[0] / "destination")
            await pilot.click(right.query_one(".open"))
            await app.workers.wait_for_complete()
            await pilot.pause()
            for name in ("photo.jpg", "second.jpg"):
                left.query_one(".directory-entries").highlighted = next(
                    i for i, entry in enumerate(left.entries) if entry[0] == name
                )
                await pilot.pause()
                await pilot.click(left.query_one(".mark-entry"))
                await pilot.pause(0.25)
            await pilot.click(left.query_one(".move-marked-clones"))
            await app.workers.wait_for_complete()
            await pilot.pause()
            await pilot.click("#bulk-local-move-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            status = str(app.screen.query_one("#bulk-local-move-status", Static).content)
            assert "Moved 1/2" in status and "journaled" in status
            assert app.screen.current_job in status
            assert (roots[0] / "destination" / "photo.jpg").exists()
            assert (roots[0] / "second.jpg").exists()
            assert (roots[1] / "photo.jpg").exists() and (roots[1] / "second.jpg").exists()

    asyncio.run(exercise())
    registry = CloneRegistry(registry_path)
    try:
        assert sorted(row["status"] for row in clone_rename.renames(registry)) == ["local_pending", "queued"]
    finally:
        registry.close()


@pytest.mark.parametrize("size", [(80, 24), (120, 40)])
def test_bulk_clone_deletion_queue_changes_no_files(browser_move_environment, size):
    registry_path, roots = browser_move_environment
    names = (".dsync-quarantine-" + "a" * 32 + "--photo.jpg",
             ".dsync-quarantine-" + "b" * 32 + "--second.jpg")
    for root in roots:
        (root / "photo.jpg").rename(root / names[0])
        (root / names[1]).write_bytes(b"second")

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=size) as pilot:
            await pilot.click("#browse")
            await app.workers.wait_for_complete()
            await pilot.pause()
            pane = list(app.screen.query(DirectoryPane))[0]
            for name in names:
                pane.query_one(".directory-entries").highlighted = next(
                    i for i, entry in enumerate(pane.entries) if entry[0] == name
                )
                await pilot.pause()
                await pilot.click(pane.query_one(".mark-entry"))
                await pilot.pause(0.25)
            await pilot.click(pane.query_one(".delete-marked-clones"))
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert isinstance(app.screen, BulkCloneDeleteScreen)
            assert app.screen.query_one("#bulk-clone-delete-confirm").disabled
            details = str(app.screen.query_one("#bulk-clone-delete-details", Static).content)
            assert all(name in details for name in names) and str(roots[1]) in details
            app.screen.query_one("#bulk-clone-delete-confirmation", Input).value = "QUEUE"
            await pilot.pause()
            await pilot.click("#bulk-clone-delete-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert all((root / name).exists() for root in roots for name in names)

    asyncio.run(exercise())
    from dsync import clone_delete
    registry = CloneRegistry(registry_path)
    try:
        jobs = clone_delete.deletions(registry)
        assert len(jobs) == 2 and all(job["pending"] == 2 for job in jobs)
    finally:
        registry.close()


def test_bulk_clone_deletion_rejects_multiple_quarantines_for_same_original(browser_move_environment):
    registry_path, roots = browser_move_environment
    names = (".dsync-quarantine-" + "a" * 32 + "--photo.jpg",
             ".dsync-quarantine-" + "b" * 32 + "--photo.jpg")
    (roots[0] / "photo.jpg").rename(roots[0] / names[0])
    (roots[0] / names[1]).write_bytes(b"photo data")
    entries = tuple((rename_anchor(roots[0], name), f".dsync-preview-{index}") for index, name in enumerate(names))
    registry = CloneRegistry(registry_path)
    try:
        with pytest.raises(CloneError, match="same original name"):
            _preview_delete_batch(registry, "Photos", entries)
        assert all((roots[0] / name).exists() for name in names)
    finally:
        registry.close()


def test_permanent_delete_reports_uncertainty_after_unlink(browser_move_environment, monkeypatch):
    registry_path, roots = browser_move_environment
    registry = CloneRegistry(registry_path)
    try:
        name = quarantine_for_delete(registry, roots[0])
        anchor = rename_anchor(roots[0], name)
        stage = ".dsync-quarantine-" + "0" * 32 + "--photo.jpg"
        preview = _preview(registry, "Photos", anchor, stage)
        fsync = os.fsync
        calls = 0

        def fail_second_sync(fd):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("simulated failure")
            fsync(fd)

        monkeypatch.setattr("dsync.tui_clone_delete.os.fsync", fail_second_sync)
        with clone_queue.job_lock(registry), pytest.raises(CloneError, match="Deletion may have completed"):
            _delete_local(registry, "Photos", anchor, preview, lambda: None)
        assert not (roots[0] / name).exists()
        assert not (roots[0] / stage).exists()
        assert (roots[1] / "photo.jpg").read_bytes() == b"photo data"
    finally:
        registry.close()


def test_browser_clone_rename_refuses_changed_membership(tmp_path):
    registry_path = tmp_path / "state.sqlite3"
    registry = CloneRegistry(registry_path)
    registry.create("Photos")
    roots = [tmp_path / "a", tmp_path / "b", tmp_path / "c"]
    for root in roots:
        root.mkdir()
        initialize(root, root.name)
        (root / "old.jpg").write_bytes(b"photo data")
    for root in roots[:2]:
        registry.add_member("Photos", root, root)
    registry.close()

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.click("#browse")
            await app.workers.wait_for_complete()
            await pilot.pause()
            pane = list(app.screen.query(DirectoryPane))[1]
            index = next(i for i, entry in enumerate(pane.entries) if entry[0] == "old.jpg")
            pane.query_one(".directory-entries").highlighted = index
            await pilot.pause()
            await pilot.click(pane.query_one(".clone-rename-entry"))
            app.screen.query_one("#clone-rename-name", Input).value = "new.jpg"
            await pilot.click("#clone-rename-preview-button")
            changed = CloneRegistry(registry_path)
            changed.add_member("Photos", roots[2], roots[2])
            changed.close()
            await pilot.click("#clone-rename-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert "changed" in str(app.screen.query_one("#clone-rename-preview", Static).content)
            assert (roots[0] / "old.jpg").exists()
            assert not (roots[0] / "new.jpg").exists()

    asyncio.run(exercise())


def test_browser_clone_rename_reports_journal_when_source_rename_fails(tmp_path, monkeypatch):
    registry_path = tmp_path / "state.sqlite3"
    registry = CloneRegistry(registry_path)
    registry.create("Photos")
    roots = [tmp_path / "a", tmp_path / "b"]
    for root in roots:
        root.mkdir()
        initialize(root, root.name)
        registry.add_member("Photos", root, root)
        (root / "old.jpg").write_bytes(b"photo data")
    registry.close()

    def interrupt(*args, **kwargs):
        raise CloneError("simulated failure")

    monkeypatch.setattr(clone_rename, "finish_file_rename", interrupt)

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.click("#browse")
            await app.workers.wait_for_complete()
            await pilot.pause()
            pane = list(app.screen.query(DirectoryPane))[1]
            index = next(i for i, entry in enumerate(pane.entries) if entry[0] == "old.jpg")
            pane.query_one(".directory-entries").highlighted = index
            await pilot.pause()
            await pilot.click(pane.query_one(".clone-rename-entry"))
            app.screen.query_one("#clone-rename-name", Input).value = "new.jpg"
            await pilot.click("#clone-rename-preview-button")
            await pilot.click("#clone-rename-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            message = str(app.screen.query_one("#clone-rename-preview", Static).content)
            assert "simulated failure" in message and "Journaled job" in message
            assert (roots[0] / "old.jpg").exists()

    asyncio.run(exercise())
    registry = CloneRegistry(registry_path)
    assert clone_rename.renames(registry)[0]["status"] == "local_pending"
    registry.close()


def test_local_rename_rejects_symlink_changed_source_and_changed_parent(tmp_path):
    registry_path = tmp_path / "state.sqlite3"
    parent = tmp_path / "parent"
    parent.mkdir()
    (parent / "original").write_text("original")
    (parent / "link").symlink_to(parent / "original")
    with pytest.raises(CloneError, match="symlinks are not supported"):
        rename_anchor(parent, "link")
    anchor = rename_anchor(parent, "original")
    (parent / "original").write_text("changed")
    with pytest.raises(CloneError, match="changed since the preview"):
        rename_local(registry_path, anchor, "new")
    assert (parent / "original").read_text() == "changed"
    anchor = rename_anchor(parent, "original")
    parent.rename(tmp_path / "old-parent")
    parent.mkdir()
    with pytest.raises(CloneError, match="directory changed"):
        rename_local(registry_path, anchor, "new")
    assert (tmp_path / "old-parent" / "original").exists()
    assert not (parent / "new").exists()


@pytest.mark.parametrize("mapped", [True, False])
def test_local_rename_blocks_clone_members_even_when_unmapped(tmp_path, mapped):
    root = tmp_path / "drive"
    root.mkdir()
    (root / "photos").mkdir()
    (root / "photos" / "file").write_text("data")
    initialize(root, "Drive")
    registry_path = tmp_path / "state.sqlite3"
    registry = CloneRegistry(registry_path)
    registry.create("Photos")
    registry.add_member("Photos", root, root / "photos")
    if not mapped:
        with registry.conn:
            registry.conn.execute("DELETE FROM mounts")
    registry.close()
    anchor = rename_anchor(root / "photos", "file")
    with pytest.raises(CloneError, match="clone members"):
        rename_local(registry_path, anchor, "renamed")
    assert (root / "photos" / "file").read_text() == "data"


def test_local_rename_blocks_pending_copy_source(tmp_path):
    roots = [tmp_path / "a", tmp_path / "b"]
    registry_path = tmp_path / "state.sqlite3"
    registry = CloneRegistry(registry_path)
    registry.create("Photos")
    for root in roots:
        root.mkdir()
        initialize(root, root.name)
        registry.add_member("Photos", root, root)
    source = tmp_path / "external"
    source.write_text("pending data")
    clone_copy.start_copy(registry, "Photos", 1, source, "file")
    registry.close()
    with pytest.raises(CloneError, match="pending copy references"):
        rename_local(registry_path, rename_anchor(tmp_path, "external"), "renamed")
    assert source.read_text() == "pending data"


def test_local_rename_waits_for_other_clone_jobs(tmp_path):
    source = tmp_path / "external"
    source.write_text("data")
    registry_path = tmp_path / "state.sqlite3"
    registry = CloneRegistry(registry_path)
    with clone_queue.job_lock(registry):
        with pytest.raises(CloneError, match="Another clone job is running"):
            rename_local(registry_path, rename_anchor(tmp_path, "external"), "renamed")
    registry.close()
    assert source.read_text() == "data"
    assert not (tmp_path / "renamed").exists()


def test_local_rename_blocks_active_registry_and_parent(tmp_path):
    directory = tmp_path / "state"
    registry_path = directory / "state.sqlite3"
    registry = CloneRegistry(registry_path)
    registry.close()
    with pytest.raises(CloneError, match="active dsync registry"):
        rename_local(registry_path, rename_anchor(directory, "state.sqlite3"), "renamed")
    with pytest.raises(CloneError, match="active dsync registry"):
        rename_local(registry_path, rename_anchor(tmp_path, "state"), "renamed")
    assert registry_path.is_file()


def test_local_rename_directory_blocks_offline_clone_drive(tmp_path):
    root = tmp_path / "drive"
    root.mkdir()
    initialize(root, "Drive")
    registry_path = tmp_path / "state.sqlite3"
    registry = CloneRegistry(registry_path)
    registry.create("Photos")
    registry.add_member("Photos", root, root)
    registry.close()
    root.rename(tmp_path / "offline")
    unrelated = tmp_path / "unrelated"
    unrelated.mkdir()
    with pytest.raises(CloneError, match="clone drives are unavailable"):
        rename_local(registry_path, rename_anchor(tmp_path, "unrelated"), "renamed")
    assert unrelated.is_dir()


def test_local_rename_blocks_parent_of_clone_member(tmp_path):
    parent = tmp_path / "parent"
    root = parent / "drive"
    root.mkdir(parents=True)
    initialize(root, "Drive")
    registry_path = tmp_path / "state.sqlite3"
    registry = CloneRegistry(registry_path)
    registry.create("Photos")
    registry.add_member("Photos", root, root)
    registry.close()
    with pytest.raises(CloneError, match="clone members"):
        rename_local(registry_path, rename_anchor(tmp_path, "parent"), "renamed")
    assert root.is_dir()


def test_local_rename_reports_failure_after_atomic_rename(tmp_path, monkeypatch):
    (tmp_path / "old").write_text("data")
    anchor = rename_anchor(tmp_path, "old")

    def fail_fsync(fd):
        raise OSError("simulated failure")

    monkeypatch.setattr("dsync.tui_files.os.fsync", fail_fsync)
    with pytest.raises(CloneError, match="rename may have completed"):
        rename_local(tmp_path / "state.sqlite3", anchor, "new")
    assert (tmp_path / "new").read_text() == "data"
    assert not (tmp_path / "old").exists()


def test_browser_previews_and_confirms_local_rename(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "original").write_text("keep")

    async def exercise():
        app = DsyncApp(tmp_path / "state.sqlite3")
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.click("#browse")
            await app.workers.wait_for_complete()
            await pilot.pause()
            pane = list(app.screen.query(DirectoryPane))[0]
            options = pane.query_one(".directory-entries")
            options.highlighted = next(i for i, entry in enumerate(pane.entries) if entry[0] == "original")
            await pilot.pause()
            await pilot.click(pane.query_one(".rename-entry"))
            app.screen.query_one("#rename-name", Input).value = "renamed"
            await pilot.click("#preview-rename")
            assert "local rename only" in str(app.screen.query_one("#rename-preview", Static).content)
            assert (tmp_path / "original").exists()
            await pilot.press("escape")
            assert (tmp_path / "original").exists()
            await pilot.pause(0.25)
            await pilot.click(pane.query_one(".rename-entry"))
            app.screen.query_one("#rename-name", Input).value = "renamed"
            await pilot.click("#preview-rename")
            await pilot.click("#confirm-rename")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert (tmp_path / "renamed").read_text() == "keep"
            assert not (tmp_path / "original").exists()

    asyncio.run(exercise())
