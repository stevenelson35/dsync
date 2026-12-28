import asyncio
import os
import tempfile
import threading
from pathlib import Path

import pytest
from typer.testing import CliRunner

from dsync import clone_copy, clone_rename, local_moves
from dsync.cli import app as cli_app
from dsync.clones import CloneError, CloneRegistry
from dsync.inventory import initialize
from dsync.tui import DirectoryPane, DsyncApp
from dsync.tui_files import _check_local_rename, directory_anchor, rename_anchor
from dsync.tui_local_move import LocalMoveScreen
from dsync.tui_local_move_jobs import ConfirmLocalMoveJobScreen, LocalMoveJobsScreen
from dsync.tui_bulk_local_transfer import BulkLocalMoveScreen


@pytest.fixture
def move_environment(tmp_path):
    if not Path("/dev/shm").is_dir() or not os.access("/dev/shm", os.W_OK):
        pytest.skip("A writable second filesystem is required.")
    with tempfile.TemporaryDirectory(prefix="dsync-test-", dir="/dev/shm") as other:
        destination = Path(other)
        if destination.stat().st_dev == tmp_path.stat().st_dev:
            pytest.skip("A second filesystem is required.")
        source = tmp_path / "source"
        source.mkdir()
        (source / "photo.jpg").write_bytes(b"photo data")
        registry = CloneRegistry(tmp_path / "state.sqlite3")
        yield registry, source, destination
        registry.close()


def _start(registry, source, destination):
    return local_moves.start_move(registry, rename_anchor(source, "photo.jpg"), directory_anchor(destination))


def test_cross_filesystem_move_verifies_and_removes_source(move_environment):
    registry, source, destination = move_environment
    before = (source / "photo.jpg").stat()
    job = _start(registry, source, destination)
    assert (source / "photo.jpg").exists() and not (destination / "photo.jpg").exists()
    local_moves.finish_move(registry, job)
    assert not (source / "photo.jpg").exists()
    assert (destination / "photo.jpg").read_bytes() == b"photo data"
    assert (destination / "photo.jpg").stat().st_mtime_ns == before.st_mtime_ns
    assert local_moves.describe_move(registry, job)["status"] == "completed"
    local_moves.finish_move(registry, job)


def test_cross_filesystem_move_recovers_after_destination_publish(move_environment, monkeypatch):
    registry, source, destination = move_environment
    job = _start(registry, source, destination)
    rename = local_moves.rename_noreplace

    def interrupt(*args, **kwargs):
        rename(*args, **kwargs)
        raise OSError("interrupted after publishing")

    with monkeypatch.context() as patch:
        patch.setattr(local_moves, "rename_noreplace", interrupt)
        with pytest.raises(OSError, match="interrupted"):
            local_moves.finish_move(registry, job)
    assert local_moves.describe_move(registry, job)["status"] == "publishing"
    assert (source / "photo.jpg").exists() and (destination / "photo.jpg").exists()
    local_moves.finish_move(registry, job)
    assert not (source / "photo.jpg").exists()
    assert (destination / "photo.jpg").read_bytes() == b"photo data"


def test_cross_filesystem_move_recovers_after_source_staging(move_environment, monkeypatch):
    registry, source, destination = move_environment
    job = _start(registry, source, destination)
    staged = local_moves._names(job)[0]
    rename = clone_rename._rename_one

    def interrupt(*args, **kwargs):
        rename(*args, **kwargs)
        raise OSError("interrupted after staging")

    with monkeypatch.context() as patch:
        patch.setattr(clone_rename, "_rename_one", interrupt)
        with pytest.raises(OSError, match="interrupted"):
            local_moves.finish_move(registry, job)
    assert local_moves.describe_move(registry, job)["status"] == "published"
    assert (source / staged).read_bytes() == b"photo data"
    assert (destination / "photo.jpg").read_bytes() == b"photo data"
    local_moves.finish_move(registry, job)
    assert not (source / staged).exists()


def test_cross_filesystem_move_preserves_source_if_destination_changes(move_environment):
    registry, source, destination = move_environment
    job = _start(registry, source, destination)

    def modify(message):
        if message.startswith("Verifying the destination and staging"):
            (destination / "photo.jpg").write_bytes(b"different")

    with pytest.raises(CloneError, match="destination changed"):
        local_moves.finish_move(registry, job, progress=modify)
    assert (source / "photo.jpg").read_bytes() == b"photo data"
    assert (destination / "photo.jpg").read_bytes() == b"different"


def test_cross_filesystem_move_refuses_recreated_original(move_environment):
    registry, source, destination = move_environment
    job = _start(registry, source, destination)
    staged = local_moves._names(job)[0]

    def recreate(message):
        if message.startswith("Verifying both copies"):
            (source / "photo.jpg").write_bytes(b"new")

    with pytest.raises(CloneError, match="original source name was recreated"):
        local_moves.finish_move(registry, job, progress=recreate)
    assert (source / staged).read_bytes() == b"photo data"
    assert (source / "photo.jpg").read_bytes() == b"new"
    assert (destination / "photo.jpg").read_bytes() == b"photo data"


def test_pending_move_protects_all_names_and_parent_directories(move_environment):
    registry, source, destination = move_environment
    job = _start(registry, source, destination)
    staged, ready, partial = local_moves._names(job)
    for path in (source / "photo.jpg", source / staged, destination / "photo.jpg",
                 destination / ready, destination / partial):
        with pytest.raises(CloneError, match="pending local move"):
            _check_local_rename(registry, path, False)
    with pytest.raises(CloneError, match="pending local move"):
        _check_local_rename(registry, source, True)


def test_cross_filesystem_move_resumes_partial_copy(move_environment):
    registry, source, destination = move_environment
    data = b"x" * (2 * 1024 * 1024)
    (source / "photo.jpg").write_bytes(data)
    job = _start(registry, source, destination)

    class Stop(Exception):
        pass

    def interrupt(message):
        if message.startswith("Copying or verifying:"):
            raise Stop()

    with pytest.raises(Stop):
        local_moves.finish_move(registry, job, progress=interrupt)
    assert (source / "photo.jpg").read_bytes() == data
    assert (destination / local_moves._names(job)[2]).exists()
    local_moves.finish_move(registry, job)
    assert not (source / "photo.jpg").exists()
    assert (destination / "photo.jpg").read_bytes() == data


def test_move_cancellation_preserves_source_and_remaining_files(move_environment):
    registry, source, destination = move_environment
    job = _start(registry, source, destination)
    partial = destination / local_moves._names(job)[2]
    partial.write_bytes(b"partial")
    local_moves.cancel_move(registry, job)
    assert local_moves.describe_move(registry, job)["status"] == "cancelled"
    assert (source / "photo.jpg").read_bytes() == b"photo data"
    assert partial.read_bytes() == b"partial"
    _check_local_rename(registry, source / "photo.jpg", False)
    with pytest.raises(CloneError, match="cancelled"):
        local_moves.finish_move(registry, job)


def test_uncertain_unlink_requires_explicit_reconciliation(move_environment, monkeypatch):
    registry, source, destination = move_environment
    job = _start(registry, source, destination)
    staged = local_moves._names(job)[0]
    unlink = os.unlink

    def interrupt(path, *args, **kwargs):
        unlink(path, *args, **kwargs)
        if path == staged:
            raise OSError("interrupted after unlink")

    with monkeypatch.context() as patch:
        patch.setattr(local_moves.os, "unlink", interrupt)
        with pytest.raises(CloneError, match="source unlink may have completed"):
            local_moves.finish_move(registry, job)
    assert local_moves.describe_move(registry, job)["status"] == "staged"
    assert not (source / "photo.jpg").exists() and not (source / staged).exists()
    assert (destination / "photo.jpg").read_bytes() == b"photo data"
    with pytest.raises(CloneError, match="staged source is missing"):
        local_moves.finish_move(registry, job)
    local_moves.reconcile_move(registry, job)
    assert local_moves.describe_move(registry, job)["status"] == "completed"


def test_move_cli_resume_requires_confirmation(move_environment, tmp_path, monkeypatch):
    registry, source, destination = move_environment
    job = _start(registry, source, destination)
    monkeypatch.setattr("dsync.cli._registry", lambda: CloneRegistry(tmp_path / "state.sqlite3"))
    runner = CliRunner()
    listing = runner.invoke(cli_app, ["local-move-list"])
    assert listing.exit_code == 0 and job in listing.output
    declined = runner.invoke(cli_app, ["local-move-resume", job], input="n\n")
    assert declined.exit_code == 0, declined.output
    assert (source / "photo.jpg").exists() and not (destination / "photo.jpg").exists()
    accepted = runner.invoke(cli_app, ["local-move-resume", job], input="y\n")
    assert accepted.exit_code == 0, accepted.output
    assert not (source / "photo.jpg").exists() and (destination / "photo.jpg").read_bytes() == b"photo data"


@pytest.mark.parametrize("size", [(80, 24), (120, 40)])
def test_browser_moves_file_across_filesystems_after_confirmation(move_environment, tmp_path, monkeypatch, size):
    registry, source, destination = move_environment
    monkeypatch.setenv("HOME", str(source))

    async def exercise():
        app = DsyncApp(tmp_path / "state.sqlite3")
        async with app.run_test(size=size) as pilot:
            await pilot.click("#browse")
            await app.workers.wait_for_complete()
            await pilot.pause()
            left, right = list(app.screen.query(DirectoryPane))
            right.query_one(".directory-path").value = str(destination)
            await pilot.click(right.query_one(".open"))
            await app.workers.wait_for_complete()
            await pilot.pause()
            left.query_one(".directory-entries").highlighted = next(
                i for i, entry in enumerate(left.entries) if entry[0] == "photo.jpg"
            )
            await pilot.pause()
            await pilot.click(left.query_one(".move-local"))
            assert isinstance(app.screen, LocalMoveScreen)
            assert not app.screen.query_one("#local-move-confirm").disabled
            await pilot.press("escape")
            assert (source / "photo.jpg").exists()
            await pilot.click(left.query_one(".move-local"))
            await pilot.click("#local-move-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert not (source / "photo.jpg").exists()
            assert (destination / "photo.jpg").read_bytes() == b"photo data"

    asyncio.run(exercise())
    assert local_moves.moves(registry)[0]["status"] == "completed"


@pytest.mark.parametrize("size", [(80, 24), (120, 40)])
def test_tui_recovers_local_move_with_separate_confirmation(move_environment, tmp_path, size):
    registry, source, destination = move_environment
    job = _start(registry, source, destination)

    async def exercise():
        app = DsyncApp(tmp_path / "state.sqlite3")
        async with app.run_test(size=size) as pilot:
            await pilot.click("#local-move-jobs")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert isinstance(app.screen, LocalMoveJobsScreen)
            assert app.screen.preview is not None and app.screen.preview["id"] == job
            await pilot.click("#local-move-job-resume")
            assert isinstance(app.screen, ConfirmLocalMoveJobScreen)
            assert app.screen.query_one("#local-move-job-confirm").disabled
            await pilot.press("escape")
            assert (source / "photo.jpg").exists()
            await pilot.click("#local-move-job-resume")
            app.screen.query_one("#local-move-job-confirmation").value = "MOVE"
            await pilot.pause()
            await pilot.click("#local-move-job-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert not (source / "photo.jpg").exists()
            assert (destination / "photo.jpg").read_bytes() == b"photo data"

    asyncio.run(exercise())


def test_move_refuses_replaced_partial_without_modifying_it(move_environment):
    registry, source, destination = move_environment
    job = _start(registry, source, destination)
    partial = destination / local_moves._names(job)[2]

    def replace_partial(message):
        if message == "Copying and verifying the destination.":
            partial.unlink()
            partial.write_bytes(b"photo")

    with pytest.raises(CloneError, match="Unsafe or invalid partial"):
        local_moves.finish_move(registry, job, progress=replace_partial)
    assert partial.read_bytes() == b"photo"
    assert (source / "photo.jpg").read_bytes() == b"photo data"
    assert not (destination / "photo.jpg").exists()


def test_pending_move_blocks_adding_clone_member_over_its_paths(move_environment):
    registry, source, destination = move_environment
    _start(registry, source, destination)
    initialize(source, "source")
    registry.create("New set")
    with pytest.raises(CloneError, match="pending local move"):
        registry.add_member("New set", source, source)
    assert (source / "photo.jpg").read_bytes() == b"photo data"


def test_move_refuses_to_cancel_if_source_was_staged_before_journal_update(move_environment, monkeypatch):
    registry, source, destination = move_environment
    job = _start(registry, source, destination)
    rename = clone_rename._rename_one

    def interrupt(*args, **kwargs):
        rename(*args, **kwargs)
        raise OSError("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(clone_rename, "_rename_one", interrupt)
        with pytest.raises(OSError, match="interrupted"):
            local_moves.finish_move(registry, job)
    with pytest.raises(CloneError, match="staged source exists"):
        local_moves.cancel_move(registry, job)
    assert (source / local_moves._names(job)[0]).exists()
    assert (destination / "photo.jpg").exists()


def test_tui_can_pause_and_resume_cross_filesystem_move(move_environment, tmp_path, monkeypatch):
    registry, source, destination = move_environment
    job = _start(registry, source, destination)
    entered, release = threading.Event(), threading.Event()
    original_verify = local_moves._verify_source

    def wait_then_verify(*args, **kwargs):
        if not entered.is_set():
            entered.set()
            if not release.wait(10):
                raise RuntimeError("Timed out waiting for pause test")
        return original_verify(*args, **kwargs)

    monkeypatch.setattr(local_moves, "_verify_source", wait_then_verify)

    async def exercise():
        app = DsyncApp(tmp_path / "state.sqlite3")
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.click("#local-move-jobs")
            await app.workers.wait_for_complete()
            await pilot.pause()
            await pilot.click("#local-move-job-resume")
            app.screen.query_one("#local-move-job-confirmation").value = "MOVE"
            await pilot.pause()
            await pilot.click("#local-move-job-confirm")
            try:
                assert await asyncio.to_thread(entered.wait, 5)
                await pilot.click("#local-move-job-pause")
            finally:
                release.set()
            await app.workers.wait_for_complete()
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert "Paused" in str(app.screen.query_one("#local-move-job-status").content)
            assert (source / "photo.jpg").read_bytes() == b"photo data"
            assert app.screen.preview is not None and app.screen.preview["id"] == job
            await pilot.click("#local-move-job-resume")
            app.screen.query_one("#local-move-job-confirmation").value = "MOVE"
            await pilot.pause()
            await pilot.click("#local-move-job-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert not (source / "photo.jpg").exists()
            assert (destination / "photo.jpg").read_bytes() == b"photo data"

    asyncio.run(exercise())


def test_allocation_interruption_keeps_source_and_partial_for_review(move_environment, monkeypatch):
    registry, source, destination = move_environment
    job = _start(registry, source, destination)
    partial = destination / local_moves._names(job)[2]
    fsync = os.fsync

    def interrupt(fd):
        fsync(fd)
        if os.path.samefile(f"/proc/self/fd/{fd}", partial):
            raise OSError("interrupted during allocation")

    with monkeypatch.context() as patch:
        patch.setattr(local_moves.os, "fsync", interrupt)
        with pytest.raises(OSError, match="interrupted during allocation"):
            local_moves.finish_move(registry, job)
    assert local_moves.describe_move(registry, job)["status"] == "allocating"
    assert (source / "photo.jpg").read_bytes() == b"photo data" and partial.exists()
    with pytest.raises(CloneError, match="partial destination already exists"):
        local_moves.finish_move(registry, job)
    local_moves.cancel_move(registry, job)
    assert partial.exists() and (source / "photo.jpg").exists()


def test_move_never_overwrites_a_destination_created_after_preview(move_environment):
    registry, source, destination = move_environment
    job = _start(registry, source, destination)
    (destination / "photo.jpg").write_bytes(b"keep")
    with pytest.raises(CloneError, match="destination exists"):
        local_moves.finish_move(registry, job)
    assert (source / "photo.jpg").read_bytes() == b"photo data"
    assert (destination / "photo.jpg").read_bytes() == b"keep"


def test_clone_copy_cannot_use_pending_move_source(move_environment, tmp_path):
    registry, source, destination = move_environment
    _start(registry, source, destination)
    registry.create("Photos")
    for name in ("clone-a", "clone-b"):
        root = tmp_path / name
        root.mkdir()
        initialize(root, name)
        registry.add_member("Photos", root, root)
    with pytest.raises(CloneError, match="pending local move"):
        clone_copy.start_copy(registry, "Photos", 1, source / "photo.jpg", "photo.jpg")
    assert (source / "photo.jpg").read_bytes() == b"photo data"


@pytest.mark.parametrize("size", [(80, 24), (120, 40)])
def test_browser_bulk_moves_files_across_filesystems(move_environment, tmp_path, monkeypatch, size):
    registry, source, destination = move_environment
    (source / "second.jpg").write_bytes(b"second")
    monkeypatch.setenv("HOME", str(source))

    async def exercise():
        app = DsyncApp(tmp_path / "state.sqlite3")
        async with app.run_test(size=size) as pilot:
            await pilot.click("#browse")
            await app.workers.wait_for_complete()
            await pilot.pause()
            left, right = list(app.screen.query(DirectoryPane))
            right.query_one(".directory-path").value = str(destination)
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
            await pilot.click(left.query_one(".move-marked"))
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert isinstance(app.screen, BulkLocalMoveScreen)
            assert not app.screen.query_one("#bulk-local-move-confirm").disabled
            assert (source / "photo.jpg").exists() and (source / "second.jpg").exists()
            await pilot.click("#bulk-local-move-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert not (source / "photo.jpg").exists() and not (source / "second.jpg").exists()
            assert (destination / "photo.jpg").read_bytes() == b"photo data"
            assert (destination / "second.jpg").read_bytes() == b"second"

    asyncio.run(exercise())
    assert len(local_moves.moves(registry)) == 2
    assert all(move["status"] == "completed" for move in local_moves.moves(registry))


def test_bulk_cross_filesystem_move_retains_failed_job_for_recovery(move_environment, tmp_path, monkeypatch):
    registry, source, destination = move_environment
    (source / "second.jpg").write_bytes(b"second")
    monkeypatch.setenv("HOME", str(source))
    finish = local_moves.finish_move

    def interrupt(registry, move_id, *args, **kwargs):
        if local_moves.describe_move(registry, move_id)["name"] == "second.jpg":
            raise CloneError("test interruption")
        return finish(registry, move_id, *args, **kwargs)

    monkeypatch.setattr(local_moves, "finish_move", interrupt)

    async def exercise():
        app = DsyncApp(tmp_path / "state.sqlite3")
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.click("#browse")
            await app.workers.wait_for_complete()
            await pilot.pause()
            left, right = list(app.screen.query(DirectoryPane))
            right.query_one(".directory-path").value = str(destination)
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
            await pilot.click(left.query_one(".move-marked"))
            await app.workers.wait_for_complete()
            await pilot.pause()
            await pilot.click("#bulk-local-move-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            status = str(app.screen.query_one("#bulk-local-move-status").content)
            assert "Moved 1/2" in status and "journaled" in status
            assert app.screen.current_job in status
            assert (destination / "photo.jpg").read_bytes() == b"photo data"
            assert (source / "second.jpg").read_bytes() == b"second"
            await pilot.press("escape")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert set(left.marked) == {"second.jpg"}

    asyncio.run(exercise())
    pending = [row for row in local_moves.moves(registry) if row["status"] != "completed"]
    assert len(pending) == 1 and pending[0]["name"] == "second.jpg"
    monkeypatch.setattr(local_moves, "finish_move", finish)
    local_moves.finish_move(registry, pending[0]["id"])
    assert (destination / "second.jpg").read_bytes() == b"second"


def test_bulk_cross_filesystem_move_can_pause_after_journaling(move_environment, tmp_path, monkeypatch):
    registry, source, destination = move_environment
    monkeypatch.setenv("HOME", str(source))
    entered, release = threading.Event(), threading.Event()
    finish = local_moves.finish_move

    def wait_then_finish(*args, **kwargs):
        entered.set()
        if not release.wait(10):
            raise RuntimeError("Timed out waiting for pause test")
        return finish(*args, **kwargs)

    monkeypatch.setattr(local_moves, "finish_move", wait_then_finish)

    async def exercise():
        app = DsyncApp(tmp_path / "state.sqlite3")
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.click("#browse")
            await app.workers.wait_for_complete()
            await pilot.pause()
            left, right = list(app.screen.query(DirectoryPane))
            right.query_one(".directory-path").value = str(destination)
            await pilot.click(right.query_one(".open"))
            await app.workers.wait_for_complete()
            await pilot.pause()
            left.query_one(".directory-entries").highlighted = next(
                i for i, entry in enumerate(left.entries) if entry[0] == "photo.jpg"
            )
            await pilot.pause()
            await pilot.click(left.query_one(".mark-entry"))
            await pilot.click(left.query_one(".move-marked"))
            await app.workers.wait_for_complete()
            await pilot.pause()
            await pilot.click("#bulk-local-move-confirm")
            try:
                assert await asyncio.to_thread(entered.wait, 5)
                await pilot.click("#bulk-local-move-pause")
            finally:
                release.set()
            await app.workers.wait_for_complete()
            await pilot.pause()
            status = str(app.screen.query_one("#bulk-local-move-status").content)
            assert "Paused after 0/1" in status and "journaled" in status
            assert (source / "photo.jpg").exists() and not (destination / "photo.jpg").exists()

    asyncio.run(exercise())
    job = local_moves.moves(registry)[0]
    monkeypatch.setattr(local_moves, "finish_move", finish)
    local_moves.finish_move(registry, job["id"])
    assert (destination / "photo.jpg").read_bytes() == b"photo data"
