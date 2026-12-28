import errno
import hashlib
import json
import os
import sqlite3
from pathlib import PurePosixPath

import pytest
from typer.testing import CliRunner

from dsync import clone_copy, clone_queue, clone_rename
from dsync.cli import app
from dsync.clones import CloneError, CloneRegistry
from dsync.inventory import initialize


@pytest.fixture
def rename_environment(tmp_path):
    registry = CloneRegistry(tmp_path / "state.sqlite3")
    registry.create("Photos")
    roots = [tmp_path / name for name in ("a", "b", "c")]
    for root in roots:
        root.mkdir()
        (root / "photos").mkdir()
        initialize(root, root.name)
        registry.add_member("Photos", root, root / "photos")
        (root / "photos" / "old.jpg").write_bytes(b"photo data")
    yield registry, roots
    registry.close()


def test_rename_journals_source_then_applies_after_offline_member_reconnects(rename_environment, tmp_path):
    registry, roots = rename_environment
    rename_id = clone_rename.start_file_rename(registry, "Photos", 1, "old.jpg", "new.jpg")
    assert (roots[0] / "photos" / "old.jpg").exists()
    assert not (roots[0] / "photos" / "new.jpg").exists()
    assert clone_rename.finish_file_rename(registry, rename_id) == rename_id
    assert (roots[0] / "photos" / "new.jpg").read_bytes() == b"photo data"
    assert all(row["status"] == "pending" for row in clone_rename.targets(registry, rename_id))
    roots[2].rename(tmp_path / "offline")
    assert clone_rename.apply_file_rename(registry, rename_id) == 1
    assert (roots[1] / "photos" / "new.jpg").read_bytes() == b"photo data"
    (tmp_path / "offline").rename(roots[2])
    assert clone_rename.apply_file_rename(registry, rename_id) == 0
    assert (roots[2] / "photos" / "new.jpg").read_bytes() == b"photo data"
    assert all(not (root / "photos" / "old.jpg").exists() for root in roots)


@pytest.mark.parametrize("registry_member", [0, 1])
def test_rename_never_moves_the_active_registry(tmp_path, registry_member):
    roots = [tmp_path / "a", tmp_path / "b"]
    for root in roots:
        root.mkdir()
        initialize(root, root.name)
    registry_path = roots[registry_member] / "state.sqlite3"
    registry = CloneRegistry(registry_path)
    try:
        registry.create("Photos")
        for root in roots:
            registry.add_member("Photos", root, root)
        if registry_member == 0:
            with pytest.raises(CloneError, match="active dsync registry"):
                clone_rename.start_file_rename(registry, "Photos", 1, "state.sqlite3", "quarantine")
            (roots[0] / "ordinary").write_text("ordinary")
            with pytest.raises(CloneError, match="active dsync registry"):
                clone_rename.inspect_file_rename(registry, "Photos", 1, "ordinary", "state.sqlite3")
        else:
            (roots[0] / "state.sqlite3").write_text("ordinary")
            job_id = clone_rename.start_file_rename(registry, "Photos", 1, "state.sqlite3", "quarantine")
            clone_rename.finish_file_rename(registry, job_id)
            with pytest.raises(CloneError, match="active dsync registry"):
                clone_rename.apply_file_rename(registry, job_id)
            assert clone_rename.targets(registry, job_id)[0]["status"] == "pending"
            assert (roots[0] / "quarantine").read_text() == "ordinary"
        assert registry.get_set("Photos")["name"] == "Photos"
        assert registry_path.is_file()
        assert not (roots[registry_member] / "quarantine").exists()
    finally:
        registry.close()


def test_move_cli_previews_and_requires_separate_propagation_confirmation(rename_environment, tmp_path, monkeypatch):
    registry, roots = rename_environment
    for root in roots:
        (root / "photos" / "destination").mkdir()
    monkeypatch.setattr("dsync.cli._registry", lambda: CloneRegistry(tmp_path / "state.sqlite3"))
    runner = CliRunner()
    args = ["clones", "move-file", "Photos", "1", "old.jpg", "destination/old.jpg"]
    preview = runner.invoke(app, args)
    assert preview.exit_code == 0, preview.output
    assert "Preview only" in preview.output
    assert clone_rename.renames(registry) == []
    applied = runner.invoke(app, [*args, "--apply"])
    assert applied.exit_code == 0, applied.output
    rename_id = clone_rename.renames(registry)[0]["id"]
    assert (roots[0] / "photos" / "destination" / "old.jpg").read_bytes() == b"photo data"
    assert not (roots[0] / "photos" / "old.jpg").exists()
    assert all((root / "photos" / "old.jpg").exists() for root in roots[1:])
    declined = runner.invoke(app, ["clones", "rename-apply", rename_id], input="n\n")
    assert declined.exit_code == 0, declined.output
    assert all((root / "photos" / "old.jpg").exists() for root in roots[1:])
    accepted = runner.invoke(app, ["clones", "rename-apply", rename_id], input="y\n")
    assert accepted.exit_code == 0, accepted.output
    assert all((root / "photos" / "destination" / "old.jpg").read_bytes() == b"photo data" for root in roots)
    assert all(not (root / "photos" / "old.jpg").exists() for root in roots)


def test_move_keeps_missing_destination_pending_and_refuses_overwrite(rename_environment):
    registry, roots = rename_environment
    for root in roots[:2]:
        (root / "photos" / "destination").mkdir()
    rename_id = clone_rename.start_file_move(registry, "Photos", 1, "old.jpg", "destination/new.jpg")
    clone_rename.finish_file_rename(registry, rename_id)
    target = roots[1] / "photos" / "destination" / "new.jpg"
    target.write_bytes(b"keep")
    with pytest.raises(CloneError, match="Both names exist"):
        clone_rename.apply_file_rename(registry, rename_id)
    assert target.read_bytes() == b"keep"
    assert (roots[1] / "photos" / "old.jpg").read_bytes() == b"photo data"
    target.unlink()
    assert clone_rename.apply_file_rename(registry, rename_id) == 1
    assert (roots[2] / "photos" / "old.jpg").exists()
    (roots[2] / "photos" / "destination").mkdir()
    assert clone_rename.apply_file_rename(registry, rename_id) == 0


def test_move_recovers_after_interruption_and_syncs_both_directories(rename_environment, monkeypatch):
    registry, roots = rename_environment
    (roots[0] / "photos" / "destination").mkdir()
    rename_id = clone_rename.start_file_move(registry, "Photos", 1, "old.jpg", "destination/new.jpg")
    fsync = os.fsync
    syncs = []

    def interrupt_second(fd):
        syncs.append(os.fstat(fd).st_ino)
        if len(syncs) == 2:
            raise OSError("simulated failure")
        fsync(fd)

    monkeypatch.setattr(os, "fsync", interrupt_second)
    with pytest.raises(CloneError, match="may have completed"):
        clone_rename.finish_file_rename(registry, rename_id)
    assert syncs == [(roots[0] / "photos").stat().st_ino, (roots[0] / "photos" / "destination").stat().st_ino]
    assert clone_rename.renames(registry)[0]["status"] == "local_pending"
    syncs.clear()

    def record_sync(fd):
        syncs.append(os.fstat(fd).st_ino)
        fsync(fd)

    monkeypatch.setattr(os, "fsync", record_sync)
    clone_rename.finish_file_rename(registry, rename_id)
    assert syncs == [(roots[0] / "photos").stat().st_ino, (roots[0] / "photos" / "destination").stat().st_ino]
    assert (roots[0] / "photos" / "destination" / "new.jpg").read_bytes() == b"photo data"
    assert not (roots[0] / "photos" / "old.jpg").exists()


def test_move_rejects_replaced_or_symlink_destination_directory(rename_environment):
    registry, roots = rename_environment
    destination = roots[0] / "photos" / "destination"
    destination.mkdir()
    _, _, _, info = clone_rename.inspect_file_move(registry, "Photos", 1, "old.jpg", "destination/new.jpg")
    destination.rename(destination.with_name("former"))
    destination.mkdir()
    with pytest.raises(CloneError, match="destination directory changed since the preview"):
        clone_rename.start_file_move(registry, "Photos", 1, "old.jpg", "destination/new.jpg",
                                     expected_destination=info)
    destination.rmdir()
    destination.symlink_to(destination.with_name("former"), target_is_directory=True)
    with pytest.raises(CloneError, match="Cannot inspect source"):
        clone_rename.start_file_move(registry, "Photos", 1, "old.jpg", "destination/new.jpg")
    assert (roots[0] / "photos" / "old.jpg").exists()
    assert clone_rename.renames(registry) == []


def test_move_refuses_destination_directory_replaced_during_verification(rename_environment):
    registry, roots = rename_environment
    destination = roots[0] / "photos" / "destination"
    destination.mkdir()
    rename_id = clone_rename.start_file_move(registry, "Photos", 1, "old.jpg", "destination/new.jpg")
    moved = destination.with_name("former")
    changed = False

    def replace_destination():
        nonlocal changed
        if not changed:
            destination.rename(moved)
            destination.mkdir()
            changed = True

    with pytest.raises(CloneError, match="parent directory changed"):
        clone_rename.finish_file_rename(registry, rename_id, replace_destination)
    assert (roots[0] / "photos" / "old.jpg").read_bytes() == b"photo data"
    assert not (moved / "new.jpg").exists()
    assert not (destination / "new.jpg").exists()
    assert clone_rename.renames(registry)[0]["status"] == "local_pending"


def test_move_refuses_destination_changed_after_journaling(rename_environment):
    registry, roots = rename_environment
    destination = roots[0] / "photos" / "destination"
    destination.mkdir()
    _, _, _, info = clone_rename.inspect_file_move(registry, "Photos", 1, "old.jpg", "destination/new.jpg")
    rename_id = clone_rename.start_file_move(registry, "Photos", 1, "old.jpg", "destination/new.jpg",
                                             expected_destination=info)
    destination.rename(destination.with_name("former"))
    destination.mkdir()
    with pytest.raises(CloneError, match="destination directory changed since the preview"):
        clone_rename.finish_file_rename(registry, rename_id, expected_destination=(info.st_dev, info.st_ino))
    assert (roots[0] / "photos" / "old.jpg").exists()
    assert not (destination / "new.jpg").exists()
    assert clone_rename.renames(registry)[0]["status"] == "local_pending"


def test_cross_filesystem_move_helper_copies_verifies_and_removes_source(rename_environment):
    registry, roots = rename_environment
    root = roots[0] / "photos"
    (root / "destination").mkdir()
    move_id = "1234567890abcdef"
    assert clone_rename._cross_filesystem_move(
        root,
        PurePosixPath("old.jpg"),
        PurePosixPath("destination/new.jpg"),
        move_id,
        len(b"photo data"),
        hashlib.sha256(b"photo data").hexdigest(),
    )
    assert not (root / "old.jpg").exists()
    assert (root / "destination/new.jpg").read_bytes() == b"photo data"


def test_move_cross_filesystem_failure_leaves_source_and_journal(rename_environment, monkeypatch):
    registry, roots = rename_environment
    (roots[0] / "photos" / "destination").mkdir()
    rename_id = clone_rename.start_file_move(registry, "Photos", 1, "old.jpg", "destination/new.jpg")

    def cross_device(*args, **kwargs):
        raise OSError(errno.EXDEV, "Invalid cross-device link")

    monkeypatch.setattr(clone_rename, "rename_noreplace", cross_device)
    with pytest.raises(CloneError, match="cross-device"):
        clone_rename.finish_file_rename(registry, rename_id)
    assert (roots[0] / "photos" / "old.jpg").read_bytes() == b"photo data"
    assert not (roots[0] / "photos" / "destination" / "new.jpg").exists()
    assert clone_rename.renames(registry)[0]["status"] == "local_pending"


def test_move_blocks_pending_jobs_at_both_paths(rename_environment):
    registry, roots = rename_environment
    (roots[0] / "photos" / "destination").mkdir()
    clone_rename.start_file_move(registry, "Photos", 1, "old.jpg", "destination/new.jpg")
    (roots[0] / "photos" / "destination" / "new.jpg").write_bytes(b"other")
    for path in ("old.jpg", "destination/new.jpg"):
        with pytest.raises(CloneError, match="pending rename"):
            clone_queue.add_file(registry, "Photos", 1, path)
    assert clone_queue.jobs(registry) == []


@pytest.mark.parametrize("destination", ["../outside", "/absolute", ".dsync/data", "old.jpg"])
def test_move_rejects_unsafe_or_unchanged_destination(rename_environment, destination):
    registry, roots = rename_environment
    with pytest.raises(CloneError):
        clone_rename.start_file_move(registry, "Photos", 1, "old.jpg", destination)
    assert (roots[0] / "photos" / "old.jpg").read_bytes() == b"photo data"
    assert clone_rename.renames(registry) == []


def test_move_portable_export_and_import(rename_environment, tmp_path):
    registry, roots = rename_environment
    for root in roots:
        (root / "photos" / "destination").mkdir()
    rename_id = clone_rename.start_file_move(registry, "Photos", 1, "old.jpg", "destination/new.jpg")
    clone_rename.finish_file_rename(registry, rename_id)
    sets_export = tmp_path / "sets.json"
    jobs_export = tmp_path / "jobs.json"
    registry.export_file(sets_export)
    clone_rename.export_renames(registry, jobs_export)
    other = CloneRegistry(tmp_path / "other.sqlite3")
    try:
        other.import_file(sets_export)
        clone_rename.import_renames(other, jobs_export)
        for root in roots:
            other.map_drive(root)
        assert clone_rename.apply_file_rename(other, rename_id) == 0
        assert all((root / "photos" / "destination" / "new.jpg").read_bytes() == b"photo data" for root in roots)
    finally:
        other.close()


def test_rename_refuses_pending_copy_and_propagation_jobs(rename_environment, tmp_path):
    registry, roots = rename_environment
    job = clone_queue.add_file(registry, "Photos", 1, "old.jpg")
    with pytest.raises(CloneError, match="pending propagation"):
        clone_rename.start_file_rename(registry, "Photos", 1, "old.jpg", "new.jpg")
    with registry.conn:
        registry.conn.execute("UPDATE clone_job_targets SET status='completed' WHERE job_id=?", (job,))
    external = tmp_path / "external"
    external.write_bytes(b"other")
    clone_copy.start_copy(registry, "Photos", 2, external, "new.jpg")
    with pytest.raises(CloneError, match="pending copy"):
        clone_rename.start_file_rename(registry, "Photos", 1, "old.jpg", "new.jpg")
    assert all((root / "photos" / "old.jpg").exists() for root in roots)
    assert clone_rename.renames(registry) == []


def test_pending_rename_blocks_new_copy_and_propagation(rename_environment, tmp_path):
    registry, roots = rename_environment
    rename_id = clone_rename.start_file_rename(registry, "Photos", 1, "old.jpg", "new.jpg")
    external = tmp_path / "external"
    external.write_bytes(b"other")
    with pytest.raises(CloneError, match="pending rename"):
        clone_queue.add_file(registry, "Photos", 1, "old.jpg")
    with pytest.raises(CloneError, match="pending rename"):
        clone_copy.start_copy(registry, "Photos", 2, external, "new.jpg")
    assert clone_queue.jobs(registry) == []
    assert clone_copy.copies(registry) == []
    clone_rename.finish_file_rename(registry, rename_id)
    assert clone_rename.apply_file_rename(registry, rename_id) == 0
    job = clone_queue.add_file(registry, "Photos", 1, "new.jpg")
    assert job
    assert all((root / "photos" / "new.jpg").exists() for root in roots)


def test_job_creation_rechecks_for_rename_after_hashing_starts(rename_environment):
    registry, _ = rename_environment
    rename_ids = []

    def create_rename():
        if not rename_ids:
            rename_ids.append(clone_rename.start_file_rename(registry, "Photos", 1, "old.jpg", "new.jpg"))

    with pytest.raises(CloneError, match="pending rename"):
        clone_queue.add_file(registry, "Photos", 1, "old.jpg", progress=create_rename)
    assert len(rename_ids) == 1
    assert clone_queue.jobs(registry) == []


def test_unrelated_jobs_remain_available_during_pending_rename(rename_environment, tmp_path):
    registry, roots = rename_environment
    for root in roots:
        (root / "photos" / "unrelated.jpg").write_bytes(b"other")
    rename_id = clone_rename.start_file_rename(registry, "Photos", 1, "old.jpg", "new.jpg")
    clone_queue.add_file(registry, "Photos", 1, "unrelated.jpg")
    external = tmp_path / "external"
    external.write_bytes(b"new")
    clone_copy.start_copy(registry, "Photos", 1, external, "another.jpg")
    clone_rename.finish_file_rename(registry, rename_id)
    assert clone_rename.apply_file_rename(registry, rename_id) == 0


def test_pending_rename_blocks_copy_source_on_remounted_drive(rename_environment, tmp_path):
    registry, roots = rename_environment
    for root in roots[:2]:
        (root / "other").mkdir()
    registry.create("Other")
    registry.add_member("Other", roots[0], roots[0] / "other")
    registry.add_member("Other", roots[1], roots[1] / "other")
    clone_rename.start_file_rename(registry, "Photos", 1, "old.jpg", "new.jpg")
    moved = tmp_path / "remounted"
    roots[1].rename(moved)
    with pytest.raises(CloneError, match="pending rename"):
        clone_copy.start_copy(registry, "Other", 1, moved / "photos" / "old.jpg", "copy.jpg")
    assert clone_copy.copies(registry) == []


def test_rename_blocks_pending_copy_source_on_remounted_drive(rename_environment, tmp_path):
    registry, roots = rename_environment
    for root in roots[:2]:
        (root / "other").mkdir()
    registry.create("Other")
    registry.add_member("Other", roots[0], roots[0] / "other")
    registry.add_member("Other", roots[1], roots[1] / "other")
    moved = tmp_path / "remounted"
    roots[1].rename(moved)
    clone_copy.start_copy(registry, "Other", 1, moved / "photos" / "old.jpg", "copy.jpg")
    with pytest.raises(CloneError, match="pending copy"):
        clone_rename.start_file_rename(registry, "Photos", 1, "old.jpg", "new.jpg")


def test_pending_rename_blocks_overlapping_new_clone_set_job(rename_environment):
    registry, roots = rename_environment
    clone_rename.start_file_rename(registry, "Photos", 1, "old.jpg", "new.jpg")
    registry.create("Other")
    registry.add_member("Other", roots[0], roots[0] / "photos")
    registry.add_member("Other", roots[1], roots[1] / "photos")
    with pytest.raises(CloneError, match="pending rename"):
        clone_queue.add_file(registry, "Other", 1, "old.jpg")
    assert clone_queue.jobs(registry) == []


def test_imported_propagation_cannot_conflict_with_pending_rename(rename_environment, tmp_path):
    registry, roots = rename_environment
    sets_export = tmp_path / "sets.json"
    registry.export_file(sets_export)
    other = CloneRegistry(tmp_path / "other.sqlite3")
    try:
        other.import_file(sets_export)
        for root in roots:
            other.map_drive(root)
        (roots[0] / "photos" / "safe.jpg").write_bytes(b"safe")
        clone_queue.add_file(other, "Photos", 1, "safe.jpg")
        clone_queue.add_file(other, "Photos", 1, "old.jpg")
        export = tmp_path / "jobs.json"
        clone_queue.export_jobs(other, export)
        data = json.loads(export.read_text())
        data["jobs"].sort(key=lambda job: job["path"] == "old.jpg")
        export.write_text(json.dumps(data))
        clone_rename.start_file_rename(registry, "Photos", 1, "old.jpg", "new.jpg")
        with pytest.raises(CloneError, match="pending rename"):
            clone_queue.import_jobs(registry, export)
        assert clone_queue.jobs(registry) == []
    finally:
        other.close()


def test_missing_rename_targets_still_block_conflicting_jobs(rename_environment):
    registry, _ = rename_environment
    rename_id = clone_rename.start_file_rename(registry, "Photos", 1, "old.jpg", "new.jpg")
    clone_rename.finish_file_rename(registry, rename_id)
    with registry.conn:
        registry.conn.execute("DELETE FROM clone_file_rename_targets WHERE rename_id=?", (rename_id,))
    with pytest.raises(CloneError, match="pending rename"):
        clone_queue.add_file(registry, "Photos", 1, "new.jpg")
    with pytest.raises(CloneError, match="pending rename"):
        clone_rename.start_file_rename(registry, "Photos", 1, "new.jpg", "another.jpg")


def test_imported_rename_cannot_conflict_with_pending_propagation(rename_environment, tmp_path):
    registry, roots = rename_environment
    sets_export = tmp_path / "sets.json"
    registry.export_file(sets_export)
    rename_id = clone_rename.start_file_rename(registry, "Photos", 1, "old.jpg", "new.jpg")
    clone_rename.finish_file_rename(registry, rename_id)
    export = tmp_path / "renames.json"
    clone_rename.export_renames(registry, export)
    other = CloneRegistry(tmp_path / "other.sqlite3")
    try:
        other.import_file(sets_export)
        for root in roots:
            other.map_drive(root)
        clone_queue.add_file(other, "Photos", 2, "old.jpg")
        with pytest.raises(CloneError, match="pending propagation"):
            clone_rename.import_renames(other, export)
        assert clone_rename.renames(other) == []
    finally:
        other.close()


def test_rename_refuses_conflicts_and_different_target_contents(rename_environment):
    registry, roots = rename_environment
    (roots[0] / "photos" / "new.jpg").write_bytes(b"keep")
    with pytest.raises(CloneError, match="already exists"):
        clone_rename.start_file_rename(registry, "Photos", 1, "old.jpg", "new.jpg")
    assert (roots[0] / "photos" / "new.jpg").read_bytes() == b"keep"
    (roots[0] / "photos" / "new.jpg").unlink()
    rename_id = clone_rename.start_file_rename(registry, "Photos", 1, "old.jpg", "new.jpg")
    clone_rename.finish_file_rename(registry, rename_id)
    (roots[1] / "photos" / "old.jpg").write_bytes(b"different")
    with pytest.raises(CloneError, match="contents differ"):
        clone_rename.apply_file_rename(registry, rename_id)
    assert (roots[1] / "photos" / "old.jpg").read_bytes() == b"different"
    assert not (roots[1] / "photos" / "new.jpg").exists()


def test_rename_recovers_when_local_rename_happened_before_journal_update(rename_environment, monkeypatch):
    registry, roots = rename_environment
    rename_id = clone_rename.start_file_rename(registry, "Photos", 1, "old.jpg", "new.jpg")
    fsync = os.fsync

    def interrupt(fd):
        raise OSError("simulated failure")

    monkeypatch.setattr(os, "fsync", interrupt)
    with pytest.raises(CloneError, match="may have completed"):
        clone_rename.finish_file_rename(registry, rename_id)
    assert (roots[0] / "photos" / "new.jpg").exists()
    assert clone_rename.renames(registry)[0]["status"] == "local_pending"
    monkeypatch.setattr(os, "fsync", fsync)
    assert clone_rename.finish_file_rename(registry, rename_id) == rename_id
    assert clone_rename.finish_file_rename(registry, rename_id) == rename_id
    assert clone_rename.apply_file_rename(registry, rename_id) == 0


def test_rename_recovers_target_after_journal_failure(rename_environment, monkeypatch):
    registry, roots = rename_environment
    rename_id = clone_rename.start_file_rename(registry, "Photos", 1, "old.jpg", "new.jpg")
    clone_rename.finish_file_rename(registry, rename_id)
    registry.conn.execute("""
        CREATE TRIGGER fail_rename_target BEFORE UPDATE ON clone_file_rename_targets
        BEGIN SELECT RAISE(ABORT, 'simulated database failure'); END
    """)
    with pytest.raises(sqlite3.IntegrityError, match="simulated database failure"):
        clone_rename.apply_file_rename(registry, rename_id)
    assert (roots[1] / "photos" / "new.jpg").exists()
    assert all(target["status"] == "pending" for target in clone_rename.targets(registry, rename_id))
    registry.conn.execute("DROP TRIGGER fail_rename_target")
    assert clone_rename.apply_file_rename(registry, rename_id) == 0


def test_rename_refuses_changed_membership(rename_environment, tmp_path):
    registry, roots = rename_environment
    rename_id = clone_rename.start_file_rename(registry, "Photos", 1, "old.jpg", "new.jpg")
    extra = tmp_path / "d"
    extra.mkdir()
    initialize(extra, "d")
    registry.add_member("Photos", extra, extra)
    with pytest.raises(CloneError, match="membership changed"):
        clone_rename.finish_file_rename(registry, rename_id)
    assert (roots[0] / "photos" / "old.jpg").exists()


def test_rename_rejects_source_changes_since_journaling(rename_environment):
    registry, roots = rename_environment
    rename_id = clone_rename.start_file_rename(registry, "Photos", 1, "old.jpg", "new.jpg")
    (roots[0] / "photos" / "old.jpg").write_bytes(b"modified")
    with pytest.raises(CloneError, match="contents differ"):
        clone_rename.finish_file_rename(registry, rename_id)
    assert (roots[0] / "photos" / "old.jpg").read_bytes() == b"modified"
    assert not (roots[0] / "photos" / "new.jpg").exists()


def test_rename_rejects_changes_since_preview(rename_environment):
    registry, roots = rename_environment
    member, _, info = clone_rename.inspect_file_rename(registry, "Photos", 1, "old.jpg", "new.jpg")
    (roots[0] / "photos" / "old.jpg").write_bytes(b"modified")
    with pytest.raises(CloneError, match="changed since the rename preview"):
        clone_rename.start_file_rename(
            registry, "Photos", 1, "old.jpg", "new.jpg",
            expected_member=(member["drive_id"], member["relative_path"]), expected_stat=info,
        )
    assert clone_rename.renames(registry) == []


def test_rename_rejects_changed_member_since_preview(rename_environment):
    registry, _ = rename_environment
    with pytest.raises(CloneError, match="membership changed"):
        clone_rename.start_file_rename(
            registry, "Photos", 1, "old.jpg", "new.jpg", expected_member=("another-drive", "."),
        )
    assert clone_rename.renames(registry) == []


def test_rename_rejects_changed_target_mapping_since_preview(rename_environment, tmp_path):
    registry, roots = rename_environment
    member, _, info = clone_rename.inspect_file_rename(registry, "Photos", 1, "old.jpg", "new.jpg")
    snapshot = tuple((m["drive_id"], m["relative_path"], m["root"]) for m in registry.members("Photos"))
    moved = tmp_path / "remounted"
    roots[1].rename(moved)
    registry.map_drive(moved)
    with pytest.raises(CloneError, match="mappings changed"):
        clone_rename.start_file_rename(
            registry, "Photos", 1, "old.jpg", "new.jpg",
            expected_member=(member["drive_id"], member["relative_path"]), expected_stat=info,
            expected_members=snapshot,
        )
    assert clone_rename.renames(registry) == []
    assert (roots[0] / "photos" / "old.jpg").exists()


def test_rename_cli_previews_and_confirms_each_phase(rename_environment, tmp_path, monkeypatch):
    registry, roots = rename_environment
    monkeypatch.setattr("dsync.cli._registry", lambda: CloneRegistry(tmp_path / "state.sqlite3"))
    runner = CliRunner()
    args = ["clones", "rename-file", "Photos", "1", "old.jpg", "new.jpg"]
    preview = runner.invoke(app, args)
    assert preview.exit_code == 0, preview.output
    assert "Preview only" in preview.output
    assert clone_rename.renames(registry) == []
    started = runner.invoke(app, [*args, "--apply"])
    assert started.exit_code == 0, started.output
    rename_id = clone_rename.renames(registry)[0]["id"]
    assert (roots[0] / "photos" / "new.jpg").exists()
    assert all((root / "photos" / "old.jpg").exists() for root in roots[1:])
    listing = runner.invoke(app, ["clones", "rename-list"])
    assert rename_id in listing.output
    assert "old.jpg -> new.jpg" in listing.output
    declined = runner.invoke(app, ["clones", "rename-apply", rename_id], input="n\n")
    assert declined.exit_code == 0, declined.output
    assert all((root / "photos" / "old.jpg").exists() for root in roots[1:])
    accepted = runner.invoke(app, ["clones", "rename-apply", rename_id], input="y\n")
    assert accepted.exit_code == 0, accepted.output
    assert all((root / "photos" / "new.jpg").read_bytes() == b"photo data" for root in roots)


def test_rename_cli_resume_requires_confirmation(rename_environment, tmp_path, monkeypatch):
    registry, roots = rename_environment
    rename_id = clone_rename.start_file_rename(registry, "Photos", 1, "old.jpg", "new.jpg")
    monkeypatch.setattr("dsync.cli._registry", lambda: CloneRegistry(tmp_path / "state.sqlite3"))
    runner = CliRunner()
    blocked = runner.invoke(app, ["clones", "rename-apply", rename_id], input="y\n")
    assert blocked.exit_code == 1
    assert "rename-resume" in blocked.output
    declined = runner.invoke(app, ["clones", "rename-resume", rename_id], input="n\n")
    assert declined.exit_code == 0, declined.output
    assert (roots[0] / "photos" / "old.jpg").exists()
    resumed = runner.invoke(app, ["clones", "rename-resume", rename_id], input="y\n")
    assert resumed.exit_code == 0, resumed.output
    assert (roots[0] / "photos" / "new.jpg").exists()
    assert all((root / "photos" / "old.jpg").exists() for root in roots[1:])


def test_rename_cli_keeps_offline_targets_pending(rename_environment, tmp_path, monkeypatch):
    registry, roots = rename_environment
    rename_id = clone_rename.start_file_rename(registry, "Photos", 1, "old.jpg", "new.jpg")
    clone_rename.finish_file_rename(registry, rename_id)
    roots[2].rename(tmp_path / "offline")
    monkeypatch.setattr("dsync.cli._registry", lambda: CloneRegistry(tmp_path / "state.sqlite3"))
    result = CliRunner().invoke(app, ["clones", "rename-apply", rename_id], input="y\n")
    assert result.exit_code == 2, result.output
    assert "1 target(s) remain pending" in result.output
    assert (roots[1] / "photos" / "new.jpg").exists()


def test_rename_cli_export_requires_finished_source_and_does_not_replace(rename_environment, tmp_path, monkeypatch):
    registry, _ = rename_environment
    rename_id = clone_rename.start_file_rename(registry, "Photos", 1, "old.jpg", "new.jpg")
    monkeypatch.setattr("dsync.cli._registry", lambda: CloneRegistry(tmp_path / "state.sqlite3"))
    runner = CliRunner()
    export = tmp_path / "portable.json"
    blocked = runner.invoke(app, ["clones", "rename-export", str(export)])
    assert blocked.exit_code == 1
    assert not export.exists()
    clone_rename.finish_file_rename(registry, rename_id)
    exported = runner.invoke(app, ["clones", "rename-export", str(export)])
    assert exported.exit_code == 0, exported.output
    imported = runner.invoke(app, ["clones", "rename-import", str(export)])
    assert imported.exit_code == 0, imported.output
    original = export.read_bytes()
    assert runner.invoke(app, ["clones", "rename-export", str(export)]).exit_code == 1
    assert export.read_bytes() == original


def test_rename_rejects_special_files_without_blocking(rename_environment):
    registry, roots = rename_environment
    (roots[0] / "photos" / "old.jpg").unlink()
    os.mkfifo(roots[0] / "photos" / "old.jpg")
    with pytest.raises(CloneError, match="Not a regular file"):
        clone_rename.start_file_rename(registry, "Photos", 1, "old.jpg", "new.jpg")
    assert not (roots[0] / "photos" / "new.jpg").exists()


def test_rename_refuses_replaced_parent_directory(rename_environment):
    registry, roots = rename_environment
    parent = roots[0] / "photos" / "nested"
    parent.mkdir()
    (roots[0] / "photos" / "old.jpg").rename(parent / "old.jpg")
    rename_id = clone_rename.start_file_rename(registry, "Photos", 1, "nested/old.jpg", "new.jpg")
    moved = roots[0] / "photos" / "moved"
    changed = False

    def replace_parent():
        nonlocal changed
        if not changed:
            parent.rename(moved)
            parent.mkdir()
            changed = True

    with pytest.raises(CloneError, match="parent directory changed"):
        clone_rename.finish_file_rename(registry, rename_id, replace_parent)
    assert (moved / "old.jpg").read_bytes() == b"photo data"
    assert not (moved / "new.jpg").exists()
    assert clone_rename.renames(registry)[0]["status"] == "local_pending"


def test_rename_refuses_a_path_shared_with_another_set(rename_environment):
    registry, roots = rename_environment
    registry.create("Other")
    registry.add_member("Other", roots[0], roots[0] / "photos")
    with pytest.raises(CloneError, match="another clone set"):
        clone_rename.start_file_rename(registry, "Photos", 1, "old.jpg", "new.jpg")
    assert (roots[0] / "photos" / "old.jpg").exists()


def test_missing_members_do_not_hide_rename_journal(rename_environment):
    registry, _ = rename_environment
    rename_id = clone_rename.start_file_rename(registry, "Photos", 1, "old.jpg", "new.jpg")
    rename = clone_rename.renames(registry)[0]
    target = clone_rename.targets(registry, rename_id)[0]
    with registry.conn:
        registry.conn.execute("DELETE FROM members WHERE set_id=? AND drive_id IN (?, ?)",
                              (rename["set_id"], rename["source_drive"], target["drive_id"]))
    assert clone_rename.renames(registry)[0]["id"] == rename_id
    assert len(clone_rename.targets(registry, rename_id)) == 2
    with pytest.raises(CloneError, match="no longer in the set"):
        clone_rename.finish_file_rename(registry, rename_id)


def test_rename_locks_registry_during_file_changes(rename_environment, tmp_path):
    registry, roots = rename_environment
    rename_id = clone_rename.start_file_rename(registry, "Photos", 1, "old.jpg", "new.jpg")
    other = sqlite3.connect(tmp_path / "state.sqlite3", timeout=0)
    attempts = []

    def try_change():
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            other.execute("UPDATE mounts SET root=? WHERE root=?", (str(tmp_path / "other"), str(roots[0])))
        attempts.append(True)

    try:
        clone_rename.finish_file_rename(registry, rename_id, try_change)
    finally:
        other.close()
    assert attempts
    assert (roots[0] / "photos" / "new.jpg").exists()


def test_export_import_renames_preserves_definitions_not_completion(rename_environment, tmp_path):
    registry, roots = rename_environment
    rename_id = clone_rename.start_file_rename(registry, "Photos", 1, "old.jpg", "new.jpg")
    export = tmp_path / "renames.json"
    with pytest.raises(CloneError, match="local-pending"):
        clone_rename.export_renames(registry, export)
    assert not export.exists()
    clone_rename.finish_file_rename(registry, rename_id)
    roots[2].rename(tmp_path / "offline")
    assert clone_rename.apply_file_rename(registry, rename_id) == 1
    (tmp_path / "offline").rename(roots[2])
    clone_rename.export_renames(registry, export)
    sets_export = tmp_path / "sets.json"
    registry.export_file(sets_export)

    other = CloneRegistry(tmp_path / "other.sqlite3")
    try:
        other.import_file(sets_export)
        clone_rename.import_renames(other, export)
        assert all(target["status"] == "pending" for target in clone_rename.targets(other, rename_id))
        for root in roots:
            other.map_drive(root)
        assert clone_rename.apply_file_rename(other, rename_id) == 0
        clone_rename.import_renames(other, export)
        assert all(target["status"] == "completed" for target in clone_rename.targets(other, rename_id))
        assert all((root / "photos" / "new.jpg").read_bytes() == b"photo data" for root in roots)
    finally:
        other.close()


def test_import_rename_rejects_bad_paths(rename_environment, tmp_path):
    registry, _ = rename_environment
    rename_id = clone_rename.start_file_rename(registry, "Photos", 1, "old.jpg", "new.jpg")
    clone_rename.finish_file_rename(registry, rename_id)
    export = tmp_path / "renames.json"
    sets_export = tmp_path / "sets.json"
    clone_rename.export_renames(registry, export)
    registry.export_file(sets_export)
    data = json.loads(export.read_text())
    invalid = dict(data["renames"][0], id="a" * 32, new_path="../outside")
    data["renames"].append(invalid)
    export.write_text(json.dumps(data))
    other = CloneRegistry(tmp_path / "other.sqlite3")
    try:
        other.import_file(sets_export)
        with pytest.raises(CloneError, match="Unsafe file path"):
            clone_rename.import_renames(other, export)
        assert clone_rename.renames(other) == []
    finally:
        other.close()


def test_import_rename_rolls_back_all_jobs_if_a_target_is_missing(rename_environment, tmp_path):
    registry, _ = rename_environment
    rename_id = clone_rename.start_file_rename(registry, "Photos", 1, "old.jpg", "new.jpg")
    clone_rename.finish_file_rename(registry, rename_id)
    export = tmp_path / "renames.json"
    sets_export = tmp_path / "sets.json"
    clone_rename.export_renames(registry, export)
    registry.export_file(sets_export)
    data = json.loads(export.read_text())
    invalid = dict(data["renames"][0], id="a" * 32, targets=data["renames"][0]["targets"][:1])
    data["renames"].append(invalid)
    export.write_text(json.dumps(data))
    other = CloneRegistry(tmp_path / "other.sqlite3")
    try:
        other.import_file(sets_export)
        with pytest.raises(CloneError, match="Target members do not match"):
            clone_rename.import_renames(other, export)
        assert clone_rename.renames(other) == []
    finally:
        other.close()


def test_import_rename_rejects_conflicting_local_job(rename_environment, tmp_path):
    registry, _ = rename_environment
    rename_id = clone_rename.start_file_rename(registry, "Photos", 1, "old.jpg", "new.jpg")
    clone_rename.finish_file_rename(registry, rename_id)
    export = tmp_path / "renames.json"
    clone_rename.export_renames(registry, export)
    data = json.loads(export.read_text())
    data["renames"][0]["digest"] = "0" * 64
    export.write_text(json.dumps(data))
    with pytest.raises(CloneError, match="Conflicting local rename"):
        clone_rename.import_renames(registry, export)
    assert clone_rename.renames(registry)[0]["digest"] != "0" * 64


@pytest.mark.parametrize("name", ["", "../escape", "/absolute", ".dsync", "old.jpg"])
def test_rename_rejects_unsafe_names(rename_environment, name):
    registry, roots = rename_environment
    with pytest.raises(CloneError):
        clone_rename.start_file_rename(registry, "Photos", 1, "old.jpg", name)
    assert (roots[0] / "photos" / "old.jpg").exists()
