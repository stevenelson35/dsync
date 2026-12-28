import os
import sqlite3

import pytest

from dsync import clone_copy, clone_queue, clone_rename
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


@pytest.mark.parametrize("name", ["", "../escape", "/absolute", ".dsync", "old.jpg"])
def test_rename_rejects_unsafe_names(rename_environment, name):
    registry, roots = rename_environment
    with pytest.raises(CloneError):
        clone_rename.start_file_rename(registry, "Photos", 1, "old.jpg", name)
    assert (roots[0] / "photos" / "old.jpg").exists()
