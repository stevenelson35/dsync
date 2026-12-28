import asyncio
import threading

import pytest
from textual.widgets import Button, Static

from dsync import clone_directory
from dsync.clones import CloneError, CloneRegistry
from dsync.inventory import initialize
from dsync.tui import BrowserScreen, DirectoryPane, DsyncApp
from dsync.tui_bulk_clone_directory_move import BulkCloneDirectoryMoveScreen, _preview_all
from dsync.tui_files import directory_anchor, rename_anchor


def test_bulk_clone_directory_move_previews_and_moves_only_sources(tmp_path):
    registry_path = tmp_path / "state.sqlite3"
    registry = CloneRegistry(registry_path)
    registry.create("Photos")
    roots = [tmp_path / name for name in ("a", "b")]
    sources = []
    for root in roots:
        root.mkdir()
        member = root / "photos"
        (member / "archive").mkdir(parents=True)
        initialize(root, root.name)
        registry.add_member("Photos", root, member)
        for name in ("one", "two"):
            folder = member / name
            folder.mkdir()
            (folder / "photo.jpg").write_bytes(name.encode())
    sources = [rename_anchor(roots[0] / "photos", name) for name in ("one", "two")]
    preview = _preview_all(
        registry, "Photos", tuple(sources), directory_anchor(roots[0] / "photos" / "archive")
    )
    assert [item.new_path for item in preview] == ["archive/one", "archive/two"]
    registry.close()

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.click("#browse")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert isinstance(app.screen, BrowserScreen)
            source_pane, target_pane = list(app.screen.query(DirectoryPane))
            source_pane.load_directory(roots[0] / "photos")
            target_pane.load_directory(roots[0] / "photos" / "archive")
            await app.workers.wait_for_complete()
            await pilot.pause()
            for name in ("one", "two"):
                index = next(i for i, entry in enumerate(source_pane.entries) if entry[0] == name)
                source_pane.query_one(".directory-entries").highlighted = index
                await pilot.pause()
                assert source_pane.selected_entry == name
                await pilot.click(source_pane.query_one(".mark-entry", Button))
                await pilot.pause(0.25)
                assert name in source_pane.marked
            await pilot.click(source_pane.query_one(".move-marked-clones", Button))
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert isinstance(app.screen, BulkCloneDirectoryMoveScreen)
            assert "one" in str(app.screen.query_one("#bulk-clone-directory-list", Static).content)
            screen = app.screen
            await pilot.click("#bulk-clone-directory-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert len(screen.completed) == 2
            assert (roots[0] / "photos" / "archive" / "one" / "photo.jpg").read_bytes() == b"one"
            assert (roots[0] / "photos" / "archive" / "two" / "photo.jpg").read_bytes() == b"two"
            assert (roots[1] / "photos" / "one" / "photo.jpg").read_bytes() == b"one"
            assert (roots[1] / "photos" / "two" / "photo.jpg").read_bytes() == b"two"

    asyncio.run(exercise())
    registry = CloneRegistry(registry_path)
    try:
        jobs = clone_directory.directory_renames(registry)
        assert len(jobs) == 2
        assert all(job["status"] == "queued" and job["pending"] == 1 for job in jobs)
    finally:
        registry.close()


def test_bulk_clone_directory_move_rejects_mixed_files_and_directories(tmp_path):
    registry = CloneRegistry(tmp_path / "state.sqlite3")
    registry.create("Photos")
    roots = [tmp_path / name for name in ("a", "b")]
    for root in roots:
        root.mkdir()
        member = root / "photos"
        member.mkdir()
        (member / "folder").mkdir()
        (member / "photo.jpg").write_bytes(b"photo")
        initialize(root, root.name)
        registry.add_member("Photos", root, member)
    with pytest.raises(CloneError, match="do not mix"):
        _preview_all(
            registry, "Photos",
            (rename_anchor(roots[0] / "photos", "folder"), rename_anchor(roots[0] / "photos", "photo.jpg")),
            directory_anchor(roots[0] / "photos"),
        )
    registry.close()


@pytest.mark.parametrize("size", [(80, 24), (120, 40)])
def test_bulk_clone_directory_move_pause_recovers_renamed_source(tmp_path, monkeypatch, size):
    registry_path = tmp_path / "state.sqlite3"
    registry = CloneRegistry(registry_path)
    registry.create("Photos")
    roots = [tmp_path / name for name in ("a", "b")]
    for root in roots:
        root.mkdir()
        (root / "archive").mkdir()
        for name in ("one", "two"):
            (root / name).mkdir()
            (root / name / "photo.jpg").write_text(name)
        initialize(root, root.name)
        registry.add_member("Photos", root, root)
    registry.close()
    entered, release = threading.Event(), threading.Event()
    rename = clone_directory.rename_noreplace

    def gate_after_rename(*args, **kwargs):
        rename(*args, **kwargs)
        entered.set()
        if not release.wait(10):
            raise TimeoutError("Pause test timed out")

    monkeypatch.setattr(clone_directory, "rename_noreplace", gate_after_rename)

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=size) as pilot:
            await pilot.click("#browse")
            await app.workers.wait_for_complete()
            await pilot.pause()
            source, destination = list(app.screen.query(DirectoryPane))
            source.load_directory(roots[0])
            destination.load_directory(roots[0] / "archive")
            await app.workers.wait_for_complete()
            await pilot.pause()
            for name in ("one", "two"):
                source.query_one(".directory-entries").highlighted = next(
                    i for i, entry in enumerate(source.entries) if entry[0] == name
                )
                await pilot.pause()
                await pilot.click(source.query_one(".mark-entry", Button))
                await pilot.pause(0.25)
            await pilot.click(source.query_one(".move-marked-clones", Button))
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert isinstance(app.screen, BulkCloneDirectoryMoveScreen)
            await pilot.click("#bulk-clone-directory-confirm")
            try:
                assert await asyncio.to_thread(entered.wait, 5)
                await pilot.click("#bulk-clone-directory-pause")
            finally:
                release.set()
            await app.workers.wait_for_complete()
            await pilot.pause()
            status = str(app.screen.query_one("#bulk-clone-directory-status", Static).content)
            assert "Paused after 0/2" in status and "journaled" in status and "Directory moves" in status
            assert (roots[0] / "archive" / "one" / "photo.jpg").read_text() == "one"
            assert (roots[0] / "two").is_dir()
            assert (roots[1] / "one").is_dir()

    asyncio.run(exercise())
    monkeypatch.setattr(clone_directory, "rename_noreplace", rename)
    registry = CloneRegistry(registry_path)
    try:
        jobs = clone_directory.directory_renames(registry)
        assert len(jobs) == 1 and jobs[0]["status"] == "local_pending"
        clone_directory.finish_directory_move(registry, jobs[0]["id"])
        assert clone_directory.describe_directory_rename(registry, jobs[0]["id"])["status"] == "queued"
        assert clone_directory.apply_directory_move(registry, jobs[0]["id"]) == 0
        assert (roots[1] / "archive" / "one" / "photo.jpg").read_text() == "one"
    finally:
        registry.close()
