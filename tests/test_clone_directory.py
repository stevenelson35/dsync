import os

import pytest

from dsync import clone_directory, clone_rename
from dsync.clones import CloneError, CloneRegistry
from dsync.inventory import initialize


@pytest.fixture
def directory_environment(tmp_path):
    registry = CloneRegistry(tmp_path / "state.sqlite3")
    registry.create("Photos")
    roots = [tmp_path / name for name in ("a", "b", "c")]
    for root in roots:
        root.mkdir()
        (root / "photos").mkdir()
        initialize(root, root.name)
        registry.add_member("Photos", root, root / "photos")
        folder = root / "photos" / "event"
        folder.mkdir()
        (folder / "photo.jpg").write_bytes(b"photo data")
        (folder / "raw").mkdir()
        (folder / "raw" / "camera.bin").write_bytes(b"camera data")
    yield registry, roots
    registry.close()


def test_directory_move_queues_source_and_resumable_targets(directory_environment):
    registry, roots = directory_environment
    for root in roots:
        (root / "photos" / "archive").mkdir()
    rename_id = clone_directory.start_directory_move(registry, "Photos", 1, "event", "archive/event")

    assert (roots[0] / "photos" / "event" / "photo.jpg").is_file()
    clone_directory.finish_directory_move(registry, rename_id)
    assert not (roots[0] / "photos" / "event").exists()
    assert (roots[0] / "photos" / "archive" / "event" / "raw" / "camera.bin").read_bytes() == b"camera data"
    assert [target["status"] for target in clone_directory.directory_targets(registry, rename_id)] == [
        "pending", "pending"
    ]

    (roots[2] / "photos").rename(roots[2] / "offline")
    assert clone_directory.apply_directory_move(registry, rename_id) == 1
    assert (roots[1] / "photos" / "archive" / "event" / "photo.jpg").read_bytes() == b"photo data"
    (roots[2] / "offline").rename(roots[2] / "photos")
    assert clone_directory.apply_directory_move(registry, rename_id) == 0
    assert all(not (root / "photos" / "event").exists() for root in roots)
    assert all((root / "photos" / "archive" / "event" / "raw" / "camera.bin").is_file() for root in roots)


def test_directory_move_refuses_different_tree_and_existing_destination(directory_environment):
    registry, roots = directory_environment
    for root in roots:
        (root / "photos" / "occupied").mkdir()
    with pytest.raises(CloneError, match="Destination already exists"):
        clone_directory.start_directory_move(registry, "Photos", 1, "event", "occupied")
    for root in roots:
        (root / "photos" / "occupied").rmdir()
        (root / "photos" / "archive").mkdir()

    (roots[1] / "photos" / "event" / "photo.jpg").write_bytes(b"different")
    rename_id = clone_directory.start_directory_move(registry, "Photos", 1, "event", "archive/event")
    clone_directory.finish_directory_move(registry, rename_id)

    with pytest.raises(CloneError, match="differs from the queued operation"):
        clone_directory.apply_directory_move(registry, rename_id)
    assert (roots[1] / "photos" / "event" / "photo.jpg").read_bytes() == b"different"
    assert not (roots[1] / "photos" / "archive" / "event").exists()


def test_interrupted_directory_move_can_be_resumed(directory_environment, monkeypatch):
    registry, roots = directory_environment
    for root in roots:
        (root / "photos" / "archive").mkdir()
    rename_id = clone_directory.start_directory_move(registry, "Photos", 1, "event", "archive/event")
    original = clone_directory.rename_noreplace

    def move_then_interrupt(*args, **kwargs):
        original(*args, **kwargs)
        raise OSError("simulated interruption")

    monkeypatch.setattr(clone_directory, "rename_noreplace", move_then_interrupt)
    with pytest.raises(OSError, match="simulated interruption"):
        clone_directory.finish_directory_move(registry, rename_id)
    assert clone_directory.describe_directory_rename(registry, rename_id)["status"] == "local_pending"

    monkeypatch.setattr(clone_directory, "rename_noreplace", original)
    clone_directory.finish_directory_move(registry, rename_id)
    assert clone_directory.describe_directory_rename(registry, rename_id)["status"] == "queued"


def test_pending_directory_move_blocks_conflicting_clone_actions(directory_environment, tmp_path):
    registry, roots = directory_environment
    for root in roots:
        (root / "photos" / "archive").mkdir()
    rename_id = clone_directory.start_directory_move(registry, "Photos", 1, "event", "archive/event")

    with pytest.raises(CloneError, match="pending directory rename"):
        clone_rename.start_file_rename(registry, "Photos", 1, "event/photo.jpg", "renamed.jpg")

    root = tmp_path / "d"
    root.mkdir()
    (root / "photos").mkdir()
    initialize(root, root.name)
    with pytest.raises(CloneError, match="pending directory move"):
        registry.add_member("Photos", root, root / "photos")
    with pytest.raises(CloneError, match="directory rename/move"):
        registry.remove_member("Photos", registry.members("Photos")[0]["drive_id"], "photos")
    assert clone_directory.describe_directory_rename(registry, rename_id)["status"] == "local_pending"


def test_completed_directory_move_remains_reviewable_after_membership_grows(directory_environment, tmp_path):
    registry, roots = directory_environment
    for root in roots:
        (root / "photos" / "archive").mkdir()
    move_id = clone_directory.start_directory_move(registry, "Photos", 1, "event", "archive/event")
    clone_directory.finish_directory_move(registry, move_id)
    assert clone_directory.apply_directory_move(registry, move_id) == 0

    new_root = tmp_path / "d"
    new_root.mkdir()
    (new_root / "photos").mkdir()
    initialize(new_root, new_root.name)
    registry.add_member("Photos", new_root, new_root / "photos")

    clone_directory.validate_directory_move(registry, move_id)
    assert clone_directory.directory_renames(registry)[0]["pending"] == 0


@pytest.mark.parametrize(
    ("old", "new"),
    [("", "archive"), ("event", "event/inside"), ("event", "event")],
)
def test_directory_move_rejects_invalid_paths(directory_environment, old, new):
    registry, _ = directory_environment
    with pytest.raises(CloneError):
        clone_directory.start_directory_move(registry, "Photos", 1, old, new)


def test_directory_manifest_rejects_symlinks_and_metadata(directory_environment, tmp_path):
    registry, roots = directory_environment
    os.symlink(tmp_path / "external", roots[0] / "photos" / "event" / "link")
    with pytest.raises(CloneError, match="symlink"):
        clone_directory.start_directory_move(registry, "Photos", 1, "event", "archive")

    (roots[0] / "photos" / "event" / "link").unlink()
    (roots[0] / "photos" / "event" / ".dsync").mkdir()
    with pytest.raises(CloneError, match="metadata"):
        clone_directory.start_directory_move(registry, "Photos", 1, "event", "archive")
