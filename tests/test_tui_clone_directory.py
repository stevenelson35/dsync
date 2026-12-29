import asyncio
import threading

import pytest
from textual.widgets import Input, Static

from dsync import clone_directory, clone_queue
from dsync.clones import CloneRegistry
from dsync.clone_quarantine import original_name
from dsync.inventory import initialize
from dsync.tui import BrowserScreen, DirectoryPane, DsyncApp
from dsync.tui_clone_directory import (
    CloneDirectoryMoveScreen,
    CloneDirectoryQueueScreen,
    ConfirmBulkDirectoryMoveScreen,
    ConfirmDirectoryMoveJobScreen,
    DirectoryMoveJobsScreen,
)


@pytest.mark.parametrize("size", [(80, 24), (120, 40)])
def test_browser_queue_tree_requires_confirmation_and_preserves_targets(tmp_path, size):
    registry_path = tmp_path / "state.sqlite3"
    registry = CloneRegistry(registry_path)
    registry.create("Photos")
    roots = [tmp_path / name for name in ("a", "b")]
    for root in roots:
        root.mkdir()
        initialize(root, root.name)
        registry.add_member("Photos", root, root)
    (roots[0] / "event" / "raw").mkdir(parents=True)
    (roots[0] / "event" / "photo.jpg").write_bytes(b"photo")
    (roots[0] / "event" / "raw" / "image").write_bytes(b"raw")
    registry.close()

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=size) as pilot:
            await pilot.click("#browse")
            await app.workers.wait_for_complete()
            await pilot.pause()
            pane = list(app.screen.query(DirectoryPane))[1]
            pane.query_one(".directory-entries").highlighted = next(
                i for i, entry in enumerate(pane.entries) if entry[0] == "event"
            )
            await pilot.pause()
            await pilot.click(pane.query_one(".queue-clone-tree"))
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert isinstance(app.screen, CloneDirectoryQueueScreen)
            details = str(app.screen.query_one("#tree-queue-details", Static).content)
            assert "event/photo.jpg" in details and "event/raw/image" in details
            assert "Target extras are left in place" in details
            await pilot.press("escape")
            assert not (roots[1] / "event").exists()
            await pilot.pause(0.25)
            await pilot.click(pane.query_one(".queue-clone-tree"))
            await app.workers.wait_for_complete()
            await pilot.pause()
            await pilot.click("#tree-queue-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert isinstance(app.screen, BrowserScreen)
            assert not (roots[1] / "event").exists()

    asyncio.run(exercise())
    registry = CloneRegistry(registry_path)
    try:
        jobs = clone_queue.jobs(registry)
        assert {job["path"] for job in jobs if job["kind"] == "file"} == {
            "event/photo.jpg", "event/raw/image"
        }
        assert {job["path"] for job in jobs if job["kind"] == "directory"} == {"event", "event/raw"}
        for job in jobs:
            assert clone_queue.apply_job(registry, job["id"]) == 0
        assert (roots[1] / "event" / "raw" / "image").read_bytes() == b"raw"
    finally:
        registry.close()


def test_browser_queue_tree_rechecks_source_before_queueing(tmp_path):
    registry_path = tmp_path / "state.sqlite3"
    registry = CloneRegistry(registry_path)
    registry.create("Photos")
    roots = [tmp_path / name for name in ("a", "b")]
    for root in roots:
        root.mkdir()
        initialize(root, root.name)
        registry.add_member("Photos", root, root)
    (roots[0] / "event").mkdir()
    (roots[0] / "event" / "photo").write_text("before")
    registry.close()

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.click("#browse")
            await app.workers.wait_for_complete()
            await pilot.pause()
            pane = list(app.screen.query(DirectoryPane))[1]
            pane.query_one(".directory-entries").highlighted = next(
                i for i, entry in enumerate(pane.entries) if entry[0] == "event"
            )
            await pilot.pause()
            await pilot.click(pane.query_one(".queue-clone-tree"))
            await app.workers.wait_for_complete()
            await pilot.pause()
            (roots[0] / "event" / "photo").write_text("after")
            await pilot.click("#tree-queue-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert "changed" in str(app.screen.query_one("#tree-queue-status", Static).content)
            assert not (roots[1] / "event").exists()

    asyncio.run(exercise())
    registry = CloneRegistry(registry_path)
    try:
        assert not clone_queue.jobs(registry)
    finally:
        registry.close()


def test_browser_queue_tree_pause_rolls_back_partial_job_batch(tmp_path, monkeypatch):
    registry_path = tmp_path / "state.sqlite3"
    registry = CloneRegistry(registry_path)
    registry.create("Photos")
    roots = [tmp_path / name for name in ("a", "b")]
    for root in roots:
        root.mkdir()
        initialize(root, root.name)
        registry.add_member("Photos", root, root)
    (roots[0] / "event").mkdir()
    for name in ("one", "two"):
        (roots[0] / "event" / name).write_text(name)
    registry.close()
    insert = clone_queue._insert_job
    entered, release = threading.Event(), threading.Event()

    def gate_first(*args, **kwargs):
        insert(*args, **kwargs)
        if not entered.is_set():
            entered.set()
            if not release.wait(10):
                raise TimeoutError("Pause test timed out")

    monkeypatch.setattr(clone_queue, "_insert_job", gate_first)

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.click("#browse")
            await app.workers.wait_for_complete()
            await pilot.pause()
            pane = list(app.screen.query(DirectoryPane))[1]
            pane.query_one(".directory-entries").highlighted = next(
                i for i, entry in enumerate(pane.entries) if entry[0] == "event"
            )
            await pilot.pause()
            await pilot.click(pane.query_one(".queue-clone-tree"))
            await app.workers.wait_for_complete()
            await pilot.pause()
            await pilot.click("#tree-queue-confirm")
            try:
                assert await asyncio.to_thread(entered.wait, 5)
                await pilot.click("#tree-queue-pause")
            finally:
                release.set()
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert "no tree jobs were queued" in str(app.screen.query_one("#tree-queue-status", Static).content)

    asyncio.run(exercise())
    registry = CloneRegistry(registry_path)
    try:
        assert not clone_queue.jobs(registry)
        assert not (roots[1] / "event").exists()
    finally:
        registry.close()


@pytest.mark.parametrize("size", [(80, 24), (120, 40)])
def test_browser_quarantines_and_restores_clone_directory(tmp_path, size):
    registry_path = tmp_path / "state.sqlite3"
    registry = CloneRegistry(registry_path)
    registry.create("Photos")
    roots = [tmp_path / name for name in ("a", "b")]
    for root in roots:
        root.mkdir()
        (root / "event" / "empty").mkdir(parents=True)
        (root / "event" / "photo.jpg").write_bytes(b"photo data")
        initialize(root, root.name)
        registry.add_member("Photos", root, root)
    registry.close()

    async def apply_targets(app, pilot):
        await pilot.press("escape")
        await pilot.click("#directory-move-jobs")
        await app.workers.wait_for_complete()
        await pilot.pause()
        await pilot.click("#directory-move-jobs-apply-targets")
        await pilot.click("#bulk-directory-move-confirm")
        await app.workers.wait_for_complete()
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=size) as pilot:
            await pilot.click("#browse")
            await app.workers.wait_for_complete()
            await pilot.pause()
            pane = list(app.screen.query(DirectoryPane))[1]
            pane.query_one(".directory-entries").highlighted = next(
                i for i, entry in enumerate(pane.entries) if entry[0] == "event"
            )
            await pilot.pause()
            button = pane.query_one(".quarantine-clones")
            assert not button.disabled
            await pilot.click(button)
            assert isinstance(app.screen, CloneDirectoryMoveScreen)
            destination = app.screen.query_one("#clone-directory-destination", Input)
            assert destination.disabled and original_name(destination.value) == "event"
            hidden = destination.value
            assert (roots[0] / "event" / "photo.jpg").exists()
            await pilot.click("#clone-directory-preview-button")
            await pilot.click("#clone-directory-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert (roots[0] / hidden / "photo.jpg").read_bytes() == b"photo data"
            assert (roots[0] / hidden / "empty").is_dir()
            assert (roots[1] / "event").is_dir() and not (roots[1] / hidden).exists()

            await apply_targets(app, pilot)
            assert (roots[1] / hidden / "photo.jpg").read_bytes() == b"photo data"
            await pilot.press("escape")
            await pilot.click("#browse")
            await app.workers.wait_for_complete()
            await pilot.pause()
            pane = list(app.screen.query(DirectoryPane))[1]
            pane.query_one(".directory-entries").highlighted = next(
                i for i, entry in enumerate(pane.entries) if entry[0] == hidden
            )
            await pilot.pause()
            assert str(pane.query_one(".quarantine-clones").label) == "Restore clones"
            await pilot.click(pane.query_one(".quarantine-clones"))
            destination = app.screen.query_one("#clone-directory-destination", Input)
            assert destination.disabled and destination.value == "event"
            (roots[0] / "event").mkdir()
            (roots[0] / "event" / "keep").write_text("keep")
            await pilot.click("#clone-directory-preview-button")
            assert app.screen.query_one("#clone-directory-confirm").disabled
            assert (roots[0] / "event" / "keep").read_text() == "keep"
            (roots[0] / "event" / "keep").unlink()
            (roots[0] / "event").rmdir()
            await pilot.pause(0.3)
            await pilot.click("#clone-directory-preview-button")
            assert not app.screen.query_one("#clone-directory-confirm").disabled, str(
                app.screen.query_one("#clone-directory-preview", Static).content
            )
            await pilot.click("#clone-directory-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert (roots[0] / "event" / "photo.jpg").read_bytes() == b"photo data"
            assert (roots[1] / hidden).is_dir()
            await apply_targets(app, pilot)
            assert all((root / "event" / "empty").is_dir() for root in roots)
            assert all(not (root / hidden).exists() for root in roots)

    asyncio.run(exercise())


def test_browser_directory_move_and_dashboard_target_recovery(tmp_path):
    registry_path = tmp_path / "state.sqlite3"
    registry = CloneRegistry(registry_path)
    registry.create("Photos")
    roots = [tmp_path / name for name in ("a", "b")]
    for root in roots:
        root.mkdir()
        (root / "photos").mkdir()
        (root / "photos" / "destination").mkdir()
        (root / "photos" / "event").mkdir()
        (root / "photos" / "event" / "photo.jpg").write_bytes(b"photo data")
        initialize(root, root.name)
        registry.add_member("Photos", root, root / "photos")
    registry.close()

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.click("#browse")
            await app.workers.wait_for_complete()
            await pilot.pause()
            pane = list(app.screen.query(DirectoryPane))[1]
            index = next(i for i, entry in enumerate(pane.entries) if entry[0] == "event")
            pane.query_one(".directory-entries").highlighted = index
            await pilot.pause()
            button = pane.query_one(".clone-rename-entry")
            assert button.label == "Clone dir move"
            assert not button.disabled
            await pilot.click(button)
            assert isinstance(app.screen, CloneDirectoryMoveScreen)
            app.screen.query_one("#clone-directory-destination", Input).value = "destination/event"
            await pilot.click("#clone-directory-preview-button")
            assert "Destination parents must already exist" in str(
                app.screen.query_one("#clone-directory-preview", Static).content
            )
            assert (roots[0] / "photos" / "event").is_dir()
            await pilot.click("#clone-directory-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert (roots[0] / "photos" / "destination" / "event" / "photo.jpg").read_bytes() == b"photo data"
            assert (roots[1] / "photos" / "event" / "photo.jpg").read_bytes() == b"photo data"
            assert isinstance(app.screen, BrowserScreen)

            await pilot.press("escape")
            assert not isinstance(app.screen, BrowserScreen)
            assert app.selected_name == "Photos"
            assert not app.query_one("#directory-move-jobs").disabled
            clicked = await pilot.click("#directory-move-jobs")
            assert clicked, app.query_one("#directory-move-jobs").region
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()
            await app.workers.wait_for_complete()
            assert isinstance(app.screen, DirectoryMoveJobsScreen)
            assert app.screen.preview is not None
            await pilot.click("#directory-move-jobs-apply")
            assert isinstance(app.screen, ConfirmDirectoryMoveJobScreen)
            await pilot.click("#directory-move-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert (roots[1] / "photos" / "destination" / "event" / "photo.jpg").read_bytes() == b"photo data"
            assert not (roots[1] / "photos" / "event").exists()

    asyncio.run(exercise())

    registry = CloneRegistry(registry_path)
    try:
        jobs = clone_directory.directory_renames(registry)
        assert len(jobs) == 1 and jobs[0]["status"] == "queued"
        assert jobs[0]["pending"] == 0
    finally:
        registry.close()


@pytest.mark.parametrize("size", [(80, 24), (120, 40)])
def test_directory_move_batch_targets_and_sources_require_separate_confirmation(tmp_path, size):
    registry_path = tmp_path / "state.sqlite3"
    registry = CloneRegistry(registry_path)
    registry.create("Photos")
    roots = [tmp_path / name for name in ("a", "b")]
    for root in roots:
        root.mkdir()
        for name in ("one", "two", "three"):
            (root / name).mkdir()
            (root / name / "photo").write_text(name)
        initialize(root, root.name)
        registry.add_member("Photos", root, root)
    for name in ("one", "two"):
        job = clone_directory.start_directory_move(registry, "Photos", 1, name, f"new-{name}")
        clone_directory.finish_directory_move(registry, job)
    clone_directory.start_directory_move(registry, "Photos", 1, "three", "new-three")
    registry.close()

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=size) as pilot:
            await pilot.click("#directory-move-jobs")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert isinstance(app.screen, DirectoryMoveJobsScreen)
            await pilot.click("#directory-move-jobs-apply-targets")
            assert isinstance(app.screen, ConfirmBulkDirectoryMoveScreen)
            assert {job.old for job in app.screen.jobs} == {"one", "two"}
            await pilot.press("escape")
            assert (roots[1] / "one").exists() and (roots[1] / "two").exists()
            await pilot.click("#directory-move-jobs-apply-targets")
            await pilot.click("#bulk-directory-move-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert (roots[1] / "new-one" / "photo").read_text() == "one"
            assert (roots[1] / "new-two" / "photo").read_text() == "two"
            assert (roots[0] / "three").exists() and (roots[1] / "three").exists()
            await app.workers.wait_for_complete()
            await pilot.pause()
            await pilot.click("#directory-move-jobs-resume-sources")
            assert isinstance(app.screen, ConfirmBulkDirectoryMoveScreen)
            assert [job.old for job in app.screen.jobs] == ["three"]
            await pilot.click("#bulk-directory-move-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert (roots[0] / "new-three" / "photo").read_text() == "three"
            assert (roots[1] / "three" / "photo").read_text() == "three"

    asyncio.run(exercise())


def test_directory_move_batch_refuses_jobs_added_after_preview(tmp_path):
    registry_path = tmp_path / "state.sqlite3"
    registry = CloneRegistry(registry_path)
    registry.create("Photos")
    roots = [tmp_path / name for name in ("a", "b")]
    for root in roots:
        root.mkdir()
        for name in ("one", "two"):
            (root / name).mkdir()
            (root / name / "photo").write_text(name)
        initialize(root, root.name)
        registry.add_member("Photos", root, root)
    job = clone_directory.start_directory_move(registry, "Photos", 1, "one", "new-one")
    clone_directory.finish_directory_move(registry, job)
    registry.close()

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.click("#directory-move-jobs")
            await app.workers.wait_for_complete()
            await pilot.pause()
            await pilot.click("#directory-move-jobs-apply-targets")
            registry = CloneRegistry(registry_path)
            try:
                new_job = clone_directory.start_directory_move(registry, "Photos", 1, "two", "new-two")
                clone_directory.finish_directory_move(registry, new_job)
            finally:
                registry.close()
            await pilot.click("#bulk-directory-move-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            status = str(app.screen.query_one("#directory-move-jobs-status", Static).content)
            assert "pending job list changed" in status
            assert (roots[1] / "one").exists() and (roots[1] / "two").exists()
            assert not (roots[1] / "new-one").exists()

    asyncio.run(exercise())


def test_directory_move_batch_pause_keeps_pending_jobs_resumable(tmp_path, monkeypatch):
    registry_path = tmp_path / "state.sqlite3"
    registry = CloneRegistry(registry_path)
    registry.create("Photos")
    roots = [tmp_path / name for name in ("a", "b")]
    for root in roots:
        root.mkdir()
        (root / "event").mkdir()
        (root / "event" / "photo").write_text("photo")
        initialize(root, root.name)
        registry.add_member("Photos", root, root)
    job = clone_directory.start_directory_move(registry, "Photos", 1, "event", "new-event")
    clone_directory.finish_directory_move(registry, job)
    registry.close()
    started, release = threading.Event(), threading.Event()
    apply = clone_directory.apply_directory_move

    def blocked_apply(registry, rename_id, progress=None, *, heartbeat=None):
        started.set()
        if not release.wait(5):
            raise RuntimeError("Test timed out waiting to release directory move.")
        if heartbeat:
            heartbeat()
        return apply(registry, rename_id, progress, heartbeat=heartbeat)

    monkeypatch.setattr(clone_directory, "apply_directory_move", blocked_apply)

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.click("#directory-move-jobs")
            await app.workers.wait_for_complete()
            await pilot.pause()
            await pilot.click("#directory-move-jobs-apply-targets")
            await pilot.click("#bulk-directory-move-confirm")
            try:
                assert await asyncio.to_thread(started.wait, 5)
                await pilot.click("#directory-move-jobs-pause")
            finally:
                release.set()
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert "Paused after 0/1" in str(app.screen.query_one("#directory-move-jobs-status", Static).content)
            assert (roots[1] / "event" / "photo").read_text() == "photo"
            monkeypatch.setattr(clone_directory, "apply_directory_move", apply)
            await app.workers.wait_for_complete()
            await pilot.pause()
            await pilot.click("#directory-move-jobs-apply-targets")
            await pilot.click("#bulk-directory-move-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert (roots[1] / "new-event" / "photo").read_text() == "photo"

    asyncio.run(exercise())


def test_directory_move_pause_after_rename_recovers_journal(tmp_path, monkeypatch):
    registry_path = tmp_path / "state.sqlite3"
    registry = CloneRegistry(registry_path)
    registry.create("Photos")
    roots = [tmp_path / name for name in ("a", "b")]
    for root in roots:
        root.mkdir()
        (root / "event").mkdir()
        (root / "event" / "photo").write_text("photo")
        initialize(root, root.name)
        registry.add_member("Photos", root, root)
    job = clone_directory.start_directory_move(registry, "Photos", 1, "event", "new-event")
    clone_directory.finish_directory_move(registry, job)
    registry.close()
    rename = clone_directory.rename_noreplace

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.click("#directory-move-jobs")
            await app.workers.wait_for_complete()
            await pilot.pause()
            screen = app.screen

            def pause_after_rename(*args, **kwargs):
                rename(*args, **kwargs)
                screen.pause_requested.set()

            monkeypatch.setattr(clone_directory, "rename_noreplace", pause_after_rename)
            await pilot.click("#directory-move-jobs-apply-targets")
            await pilot.click("#bulk-directory-move-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert "Paused after 0/1" in str(screen.query_one("#directory-move-jobs-status", Static).content)
            assert (roots[1] / "new-event" / "photo").read_text() == "photo"
            registry = CloneRegistry(registry_path)
            try:
                assert clone_directory.directory_renames(registry)[0]["pending"] == 1
            finally:
                registry.close()
            monkeypatch.setattr(clone_directory, "rename_noreplace", rename)
            await app.workers.wait_for_complete()
            await pilot.pause()
            await pilot.click("#directory-move-jobs-apply-targets")
            await pilot.click("#bulk-directory-move-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            registry = CloneRegistry(registry_path)
            try:
                assert clone_directory.directory_renames(registry)[0]["pending"] == 0
            finally:
                registry.close()

    asyncio.run(exercise())
