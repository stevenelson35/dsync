import json
import shutil
import sqlite3

import pytest
from typer.testing import CliRunner

from dsync.cli import app
from dsync import clone_compare, clone_copy, clone_discovery, clone_queue, clone_reconcile, clone_rename
from dsync.clone_compare import compare_set
from dsync.clones import CloneError, CloneRegistry
from dsync.inventory import initialize


@pytest.fixture
def registered_roots(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    for root in (a, b):
        root.mkdir()
        (root / "photos").mkdir()
        initialize(root, root.name)
    return a, b


def test_clone_sets_export_without_mounts_and_import_on_another_machine(tmp_path, registered_roots):
    a, b = registered_roots
    registry = CloneRegistry(tmp_path / "one" / "state.sqlite3")
    registry.create("Photos")
    registry.add_member("Photos", a, a / "photos")
    registry.add_member("Photos", b, b / "photos")
    exported = tmp_path / "portable.json"
    registry.export_file(exported)
    registry.close()
    assert str(a) not in exported.read_text()
    assert str(b) not in exported.read_text()

    moved = tmp_path / "remounted"
    shutil.move(a, moved)
    other = CloneRegistry(tmp_path / "two" / "state.sqlite3")
    other.import_file(exported)
    other.import_file(exported)
    assert all(member["root"] is None for member in other.members("Photos"))
    other.map_drive(moved)
    members = other.members("Photos")
    assert next(row for row in members if row["drive_name"] == "a")["root"] == str(moved)
    other.close()


def test_clone_groups_round_trip_and_reject_conflicts(tmp_path):
    registry = CloneRegistry(tmp_path / "source.sqlite3")
    first = registry.create("Inbox")
    second = registry.create("Inbox 2")
    group = registry.save_group("Inbox sets", (first, second))
    path = tmp_path / "groups.json"
    registry.export_file(path)
    assert json.loads(path.read_text())["version"] == 2
    remote = CloneRegistry(tmp_path / "remote.sqlite3")
    try:
        remote.import_file(path)
        remote.import_file(path)
        assert [row["name"] for row in remote.group_sets(group)] == ["Inbox", "Inbox 2"]
        remote.save_group("Inbox sets", (first,), group_id=group)
        with pytest.raises(CloneError, match="differs from the local definition"):
            remote.import_file(path)
        assert [row["name"] for row in remote.group_sets(group)] == ["Inbox"]
    finally:
        registry.close()
        remote.close()


def test_clone_group_save_rolls_back_invalid_membership(tmp_path):
    registry = CloneRegistry(tmp_path / "state.sqlite3")
    first = registry.create("Inbox")
    group = registry.save_group("Inbox sets", (first,))
    try:
        with pytest.raises(CloneError, match="invalid"):
            registry.save_group("Changed", ("missing",), group_id=group)
        assert registry.groups()[0]["name"] == "Inbox sets"
        assert [row["id"] for row in registry.group_sets(group)] == [first]
    finally:
        registry.close()


def test_group_import_rejects_unknown_set_without_partial_import(tmp_path):
    registry = CloneRegistry(tmp_path / "source.sqlite3")
    first = registry.create("Inbox")
    registry.save_group("Inbox sets", (first,))
    path = tmp_path / "groups.json"
    registry.export_file(path)
    registry.close()
    data = json.loads(path.read_text())
    data["groups"][0]["set_ids"] = ["missing"]
    path.write_text(json.dumps(data))
    remote = CloneRegistry(tmp_path / "remote.sqlite3")
    try:
        with pytest.raises(CloneError, match="Invalid clone group"):
            remote.import_file(path)
        assert not remote.sets() and not remote.groups()
    finally:
        remote.close()


def test_remove_offline_member_discards_only_its_cached_entries(tmp_path, registered_roots):
    a, b = registered_roots
    for root in (a, b):
        (root / "photos" / "keep.txt").write_text("keep")
    registry = CloneRegistry(tmp_path / "state.sqlite3")
    registry.create("Photos")
    for root in (a, b):
        registry.add_member("Photos", root, root / "photos")
    old_export = tmp_path / "old.json"
    registry.export_file(old_export)
    compare_set(registry, "Photos")
    before = registry.members("Photos")
    removed = before[1]
    moved = tmp_path / "offline"
    b.rename(moved)
    registry.remove_member("Photos", removed["drive_id"], removed["relative_path"])
    assert [row["drive_name"] for row in registry.members("Photos")] == ["a"]
    assert (moved / "photos" / "keep.txt").read_text() == "keep"
    assert (a / "photos" / "keep.txt").read_text() == "keep"
    assert {row["drive_id"] for row in registry.conn.execute("SELECT drive_id FROM clone_entries")} == {
        before[0]["drive_id"]
    }
    with pytest.raises(CloneError, match="differs from the local definition"):
        registry.import_file(old_export)
    registry.close()


def test_remove_member_rolls_back_index_and_rechecks_preview(tmp_path, registered_roots):
    a, b = registered_roots
    registry = CloneRegistry(tmp_path / "state.sqlite3")
    registry.create("Photos")
    for root in (a, b):
        (root / "photos" / "file").write_text("data")
        registry.add_member("Photos", root, root / "photos")
    compare_set(registry, "Photos")
    members = registry.members("Photos")
    target = members[1]
    with pytest.raises(CloneError, match="changed"):
        registry.remove_member("Photos", target["drive_id"], target["relative_path"], expected_members=())
    registry.conn.execute("""
        CREATE TRIGGER reject_member_removal BEFORE DELETE ON members
        BEGIN SELECT RAISE(ABORT, 'simulated failure'); END
    """)
    with pytest.raises(sqlite3.IntegrityError, match="simulated failure"):
        registry.remove_member("Photos", target["drive_id"], target["relative_path"])
    assert len(registry.members("Photos")) == 2
    assert registry.conn.execute("SELECT COUNT(*) FROM clone_entries").fetchone()[0] == 2
    registry.close()


@pytest.mark.parametrize("kind", ["propagation-pending", "copy-pending", "copy-queued",
                                  "rename-pending", "rename-queued"])
def test_remove_member_refuses_history_and_unfinished_jobs(tmp_path, registered_roots, kind):
    a, b = registered_roots
    registry = CloneRegistry(tmp_path / "state.sqlite3")
    registry.create("Photos")
    for root in (a, b):
        (root / "photos" / "old.txt").write_text("data")
        registry.add_member("Photos", root, root / "photos")
    if kind.startswith("propagation"):
        job = clone_queue.add_file(registry, "Photos", 1, "old.txt")
        if kind == "propagation-completed":
            clone_queue.apply_job(registry, job)
        elif kind == "propagation-cancelled":
            clone_queue.cancel_job(registry, job)
    elif kind.startswith("copy"):
        source = tmp_path / "outside.txt"
        source.write_text("data")
        copy_id = clone_copy.start_copy(registry, "Photos", 1 if kind == "copy-pending" else 2, source, "copy.txt")
        if kind == "copy-queued":
            clone_copy.finish_copy(registry, copy_id)
    else:
        rename = clone_rename.start_file_rename(registry, "Photos", 1, "old.txt", "new.txt")
        if kind == "rename-queued":
            clone_rename.finish_file_rename(registry, rename)
    members = registry.members("Photos")
    target = members[0] if kind == "copy-pending" else members[1]
    with pytest.raises(CloneError, match="prevents removal"):
        registry.remove_member("Photos", target["drive_id"], target["relative_path"])
    assert len(registry.members("Photos")) == 2
    registry.close()


@pytest.mark.parametrize("resolved", ["completed", "cancelled"])
def test_remove_member_allows_resolved_job_history(tmp_path, registered_roots, resolved):
    a, b = registered_roots
    registry = CloneRegistry(tmp_path / "state.sqlite3")
    registry.create("Photos")
    for root in (a, b):
        (root / "photos").mkdir(exist_ok=True)
        (root / "photos" / "old.txt").write_text("data")
        registry.add_member("Photos", root, root / "photos")
    job = clone_queue.add_file(registry, "Photos", 1, "old.txt")
    if resolved == "completed":
        assert clone_queue.apply_job(registry, job) == 0
    else:
        clone_queue.cancel_job(registry, job)
    target = registry.members("Photos")[1]
    registry.remove_member("Photos", target["drive_id"], target["relative_path"])
    assert len(registry.members("Photos")) == 1
    assert clone_queue.jobs(registry) == []
    registry.close()


def test_remove_member_refuses_while_other_job_holds_lock(tmp_path, registered_roots):
    a, _ = registered_roots
    registry = CloneRegistry(tmp_path / "state.sqlite3")
    registry.create("Photos")
    registry.add_member("Photos", a, a / "photos")
    member = registry.members("Photos")[0]
    with clone_queue.job_lock(registry):
        with pytest.raises(CloneError, match="Another clone job"):
            registry.remove_member("Photos", member["drive_id"], member["relative_path"])
    assert len(registry.members("Photos")) == 1
    registry.close()


def test_remove_new_member_does_not_discard_older_unrelated_job(tmp_path, registered_roots):
    a, b = registered_roots
    c = tmp_path / "c"
    c.mkdir()
    (c / "photos").mkdir()
    initialize(c, "c")
    registry = CloneRegistry(tmp_path / "state.sqlite3")
    registry.create("Photos")
    for root in (a, b):
        registry.add_member("Photos", root, root / "photos")
    (a / "photos" / "file").write_text("data")
    job = clone_queue.add_file(registry, "Photos", 1, "file")
    registry.add_member("Photos", c, c / "photos")
    member = registry.members("Photos")[2]
    registry.remove_member("Photos", member["drive_id"], member["relative_path"])
    assert clone_queue.jobs(registry)[0]["id"] == job
    assert clone_queue.apply_job(registry, job) == 0
    assert (b / "photos" / "file").read_text() == "data"
    registry.close()


def test_cli_remove_requires_confirmation_and_preserves_files(tmp_path, registered_roots, monkeypatch):
    a, _ = registered_roots
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    registry = CloneRegistry(tmp_path / "home" / ".local" / "share" / "dsync" / "clones.sqlite3")
    registry.create("Photos")
    registry.add_member("Photos", a, a / "photos")
    registry.close()
    runner = CliRunner()
    declined = runner.invoke(app, ["clones", "remove", "Photos", "1"], input="n\n")
    assert declined.exit_code != 0
    registry = CloneRegistry(tmp_path / "home" / ".local" / "share" / "dsync" / "clones.sqlite3")
    assert len(registry.members("Photos")) == 1
    registry.close()
    accepted = runner.invoke(app, ["clones", "remove", "Photos", "1"], input="y\n")
    assert accepted.exit_code == 0, accepted.output
    assert (a / "photos").is_dir()
    registry = CloneRegistry(tmp_path / "home" / ".local" / "share" / "dsync" / "clones.sqlite3")
    assert registry.members("Photos") == []
    registry.close()


def test_cli_remove_rechecks_jobs_created_after_preview(tmp_path, registered_roots, monkeypatch):
    a, b = registered_roots
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    path = home / ".local" / "share" / "dsync" / "clones.sqlite3"
    registry = CloneRegistry(path)
    registry.create("Photos")
    for root in (a, b):
        registry.add_member("Photos", root, root / "photos")
    (a / "photos" / "file").write_text("data")
    registry.close()

    def create_job(*args, **kwargs):
        other = CloneRegistry(path)
        try:
            clone_queue.add_file(other, "Photos", 1, "file")
        finally:
            other.close()
        return True

    monkeypatch.setattr("dsync.cli.typer.confirm", create_job)
    result = CliRunner().invoke(app, ["clones", "remove", "Photos", "2"])
    assert result.exit_code == 1
    assert "prevents removal" in result.output
    registry = CloneRegistry(path)
    assert len(registry.members("Photos")) == 2
    assert len(clone_queue.jobs(registry)) == 1
    registry.close()


def test_duplicate_markers_and_overlapping_members_are_rejected(tmp_path, registered_roots):
    a, b = registered_roots
    registry = CloneRegistry(tmp_path / "state.sqlite3")
    registry.create("Photos")
    registry.add_member("Photos", a, a / "photos")
    with pytest.raises(CloneError, match="must not overlap"):
        registry.add_member("Photos", a, a)
    shutil.copy2(a / ".dsync" / "drive.json", b / ".dsync" / "drive.json")
    with pytest.raises(CloneError, match="same drive marker"):
        registry.map_drive(b)
    registry.close()


def test_remapping_succeeds_when_old_mount_directory_is_empty(tmp_path, registered_roots):
    a, _ = registered_roots
    registry = CloneRegistry(tmp_path / "state.sqlite3")
    registry.create("Photos")
    registry.add_member("Photos", a, a / "photos")
    moved = tmp_path / "new-mount"
    shutil.move(a, moved)
    a.mkdir()
    registry.map_drive(moved)
    assert registry.members("Photos")[0]["root"] == str(moved)
    registry.close()


def test_discovery_previews_and_atomically_remaps_swapped_roots(tmp_path, registered_roots, monkeypatch):
    a, b = registered_roots
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    registry = CloneRegistry(home / ".local" / "share" / "dsync" / "clones.sqlite3")
    registry.create("Photos")
    for root in (a, b):
        registry.add_member("Photos", root, root / "photos")
    original = {row["drive_name"]: row["root"] for row in registry.members("Photos")}
    registry.close()
    a.rename(tmp_path / "temporary")
    b.rename(a)
    (tmp_path / "temporary").rename(b)
    runner = CliRunner()
    args = ["clones", "discover", str(tmp_path), "--depth", "1"]
    result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output
    assert "Preview only" in result.output
    registry = CloneRegistry(home / ".local" / "share" / "dsync" / "clones.sqlite3")
    assert {row["drive_name"]: row["root"] for row in registry.members("Photos")} == original
    registry.close()
    result = runner.invoke(app, [*args, "--apply"])
    assert result.exit_code == 0, result.output
    assert "Mappings updated" in result.output
    registry = CloneRegistry(home / ".local" / "share" / "dsync" / "clones.sqlite3")
    assert {row["drive_name"]: row["root"] for row in registry.members("Photos")} == {
        "a": str(b), "b": str(a),
    }
    registry.close()


def test_discovery_unmaps_only_displaced_stale_root(tmp_path, registered_roots):
    a, b = registered_roots
    registry = CloneRegistry(tmp_path / "state.sqlite3")
    registry.create("Photos")
    for root in (a, b):
        registry.add_member("Photos", root, root / "photos")
    a.rename(tmp_path / "offline")
    b.rename(a)
    plan = clone_discovery.discover(registry, a, 0)
    assert len(plan.displaced) == 1
    clone_discovery.apply(registry, plan)
    assert {row["drive_name"]: row["root"] for row in registry.members("Photos")} == {
        "a": None, "b": str(a),
    }
    registry.close()


def test_discovery_respects_depth_and_does_not_follow_symlinks(tmp_path, registered_roots):
    a, _ = registered_roots
    registry = CloneRegistry(tmp_path / "state.sqlite3")
    registry.create("Photos")
    registry.add_member("Photos", a, a / "photos")
    (tmp_path / "alias").symlink_to(a, target_is_directory=True)
    assert not clone_discovery.discover(registry, tmp_path, 0).mappings
    plan = clone_discovery.discover(registry, tmp_path, 1)
    assert [item.root for item in plan.mappings] == [a]
    registry.close()


def test_discovery_refuses_duplicate_markers_without_changing_mappings(tmp_path, registered_roots):
    a, b = registered_roots
    registry = CloneRegistry(tmp_path / "state.sqlite3")
    registry.create("Photos")
    for root in (a, b):
        registry.add_member("Photos", root, root / "photos")
    original = [row["root"] for row in registry.members("Photos")]
    shutil.copy2(a / ".dsync" / "drive.json", b / ".dsync" / "drive.json")
    with pytest.raises(CloneError, match="same drive marker"):
        clone_discovery.discover(registry, tmp_path, 1)
    assert [row["root"] for row in registry.members("Photos")] == original
    registry.close()


def test_discovery_refuses_duplicate_at_existing_mapping_outside_search(tmp_path, registered_roots):
    a, _ = registered_roots
    registry = CloneRegistry(tmp_path / "state.sqlite3")
    registry.create("Photos")
    registry.add_member("Photos", a, a / "photos")
    duplicate = tmp_path / "duplicate"
    (duplicate / ".dsync").mkdir(parents=True)
    shutil.copy2(a / ".dsync" / "drive.json", duplicate / ".dsync" / "drive.json")
    with pytest.raises(CloneError, match="same drive marker"):
        clone_discovery.discover(registry, duplicate, 0)
    assert registry.members("Photos")[0]["root"] == str(a)
    registry.close()


def test_discovery_rechecks_marker_before_applying(tmp_path, registered_roots):
    a, b = registered_roots
    registry = CloneRegistry(tmp_path / "state.sqlite3")
    registry.create("Photos")
    for root in (a, b):
        registry.add_member("Photos", root, root / "photos")
    original = [row["root"] for row in registry.members("Photos")]
    plan = clone_discovery.discover(registry, tmp_path, 1)
    shutil.copy2(a / ".dsync" / "drive.json", b / ".dsync" / "drive.json")
    with pytest.raises(CloneError, match="marker changed"):
        clone_discovery.apply(registry, plan)
    assert [row["root"] for row in registry.members("Photos")] == original
    registry.close()


def test_discovery_rolls_back_all_mappings_on_database_failure(tmp_path, registered_roots):
    a, b = registered_roots
    registry = CloneRegistry(tmp_path / "state.sqlite3")
    registry.create("Photos")
    for root in (a, b):
        registry.add_member("Photos", root, root / "photos")
    original = {row["drive_name"]: row["root"] for row in registry.members("Photos")}
    a.rename(tmp_path / "temporary")
    b.rename(a)
    (tmp_path / "temporary").rename(b)
    plan = clone_discovery.discover(registry, tmp_path, 1)
    registry.conn.execute("""
        CREATE TRIGGER fail_mapping BEFORE INSERT ON mounts
        BEGIN SELECT RAISE(ABORT, 'simulated failure'); END
    """)
    with pytest.raises(sqlite3.IntegrityError, match="simulated failure"):
        clone_discovery.apply(registry, plan)
    assert {row["drive_name"]: row["root"] for row in registry.members("Photos")} == original
    registry.close()


def test_discovery_reports_invalid_marker_and_scan_errors(tmp_path, registered_roots, monkeypatch):
    a, _ = registered_roots
    registry = CloneRegistry(tmp_path / "state.sqlite3")
    registry.create("Photos")
    registry.add_member("Photos", a, a / "photos")
    marker = a / ".dsync" / "drive.json"
    original = marker.read_text()
    marker.write_text("[]")
    with pytest.raises(CloneError, match="Invalid drive marker"):
        clone_discovery.discover(registry, a, 0)
    marker.write_text(original)

    def unreadable(path):
        raise PermissionError(f"Cannot read {path}")

    monkeypatch.setattr(clone_discovery.os, "scandir", unreadable)
    with pytest.raises(CloneError, match="Cannot read"):
        clone_discovery.discover(registry, a, 1)
    registry.close()


@pytest.mark.parametrize("relative", ["../outside", "/absolute", ".dsync/data"])
def test_import_rejects_unsafe_paths_atomically(tmp_path, relative):
    data = {"version": 1, "sets": [
        {"id": "id", "name": "Photos", "members": [
            {"drive_id": "drive", "drive_name": "A", "relative_path": relative}
        ]}
    ]}
    exported = tmp_path / "portable.json"
    exported.write_text(json.dumps(data))
    registry = CloneRegistry(tmp_path / "state.sqlite3")
    with pytest.raises(CloneError, match="Unsafe"):
        registry.import_file(exported)
    assert registry.sets() == []
    registry.close()


def test_import_rejects_diverged_definitions_without_modifying_registry(tmp_path, registered_roots):
    a, b = registered_roots
    one = CloneRegistry(tmp_path / "one.sqlite3")
    one.create("Photos")
    one.add_member("Photos", a, a / "photos")
    exported = tmp_path / "portable.json"
    one.export_file(exported)
    two = CloneRegistry(tmp_path / "two.sqlite3")
    two.import_file(exported)
    two.add_member("Photos", b, b / "photos")
    with pytest.raises(CloneError, match="differs"):
        two.import_file(exported)
    assert len(two.members("Photos")) == 2
    one.close()
    two.close()


def test_clone_commands_round_trip_with_different_home(tmp_path, registered_roots, monkeypatch):
    a, _ = registered_roots
    runner = CliRunner()
    monkeypatch.setenv("HOME", str(tmp_path / "home-one"))
    assert runner.invoke(app, ["clones", "create", "Photos"]).exit_code == 0
    added = runner.invoke(app, ["clones", "add", "Photos", str(a), str(a / "photos")])
    assert added.exit_code == 0, added.output
    exported = tmp_path / "portable.json"
    assert runner.invoke(app, ["clones", "export", str(exported)]).exit_code == 0
    monkeypatch.setenv("HOME", str(tmp_path / "home-two"))
    assert runner.invoke(app, ["clones", "import", str(exported)]).exit_code == 0
    assert "(not mapped)" in runner.invoke(app, ["clones", "list"]).output
    assert runner.invoke(app, ["clones", "map", str(a)]).exit_code == 0
    assert str(a) in runner.invoke(app, ["clones", "list"]).output


def test_compare_multiple_members_incremental_and_full(tmp_path, registered_roots):
    a, b = registered_roots
    c = tmp_path / "c"
    c.mkdir()
    (c / "photos").mkdir()
    initialize(c, "c")
    for root in (a, b, c):
        (root / "photos" / "same.txt").write_text("same")
    (a / "photos" / "extra.txt").write_text("only on a")
    (a / "photos" / "different.txt").write_text("one")
    (b / "photos" / "different.txt").write_text("two")
    (c / "photos" / "different.txt").write_text("one")
    (c / "photos" / "empty").mkdir()
    registry = CloneRegistry(tmp_path / "state.sqlite3")
    registry.create("Photos")
    for root in (a, b, c):
        registry.add_member("Photos", root, root / "photos")
    updates = []
    comparison = compare_set(registry, "Photos", progress=lambda *args: updates.append(args))
    differences = {row["path"]: (row["present"], row["versions"]) for row in comparison.differences()}
    assert differences == {"different.txt": (3, 2), "empty": (1, 1), "extra.txt": (1, 1)}
    assert updates[-1][2:] == (2, 0)

    updates.clear()
    compare_set(registry, "Photos", progress=lambda *args: updates.append(args))
    assert updates[-1][2:] == (0, 2)
    updates.clear()
    compare_set(registry, "Photos", full=True, progress=lambda *args: updates.append(args))
    assert updates[-1][2:] == (2, 0)
    registry.close()


def test_compare_refuses_offline_member_and_changed_marker(tmp_path, registered_roots):
    a, b = registered_roots
    registry = CloneRegistry(tmp_path / "state.sqlite3")
    registry.create("Photos")
    registry.add_member("Photos", a, a / "photos")
    registry.add_member("Photos", b, b / "photos")
    shutil.move(b, tmp_path / "unplugged")
    with pytest.raises(CloneError, match="comparison is incomplete|Cannot access"):
        compare_set(registry, "Photos")
    shutil.move(tmp_path / "unplugged", b)
    shutil.copy2(a / ".dsync" / "drive.json", b / ".dsync" / "drive.json")
    with pytest.raises(CloneError, match="marker changed"):
        compare_set(registry, "Photos")
    registry.close()


def test_compare_refuses_symlinks_and_rolls_back_failed_scan(tmp_path, registered_roots):
    a, b = registered_roots
    (a / "photos" / "safe.txt").write_text("old")
    (b / "photos" / "safe.txt").write_text("old")
    registry = CloneRegistry(tmp_path / "state.sqlite3")
    registry.create("Photos")
    registry.add_member("Photos", a, a / "photos")
    registry.add_member("Photos", b, b / "photos")
    assert list(compare_set(registry, "Photos").differences()) == []
    (a / "photos" / "safe.txt").write_text("changed")
    (b / "photos" / "link").symlink_to(b / "photos" / "safe.txt")
    with pytest.raises(CloneError, match="symlink"):
        compare_set(registry, "Photos")
    old = registry.conn.execute(
        "SELECT size FROM clone_entries WHERE drive_id=? AND path='safe.txt'",
        (next(member["drive_id"] for member in registry.members("Photos") if member["drive_name"] == "a"),),
    ).fetchone()
    assert old["size"] == 3
    registry.close()


def test_compare_cli_reports_inconsistency_with_exit_two(tmp_path, registered_roots, monkeypatch):
    a, b = registered_roots
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    runner = CliRunner()
    assert runner.invoke(app, ["clones", "create", "Photos"]).exit_code == 0
    for root in (a, b):
        assert runner.invoke(app, ["clones", "add", "Photos", str(root), str(root / "photos")]).exit_code == 0
    (a / "photos" / "only.txt").write_text("only")
    result = runner.invoke(app, ["clones", "compare", "Photos", "--paths"])
    assert result.exit_code == 2, result.output
    assert "only.txt\t1/2 present; 1 version(s)" in result.output
    assert "SHA-256" in result.output
    assert "missing" in result.output
    assert "1 differing path(s)." in result.output


def test_compare_stops_if_drive_disappears_during_scan(tmp_path, registered_roots):
    a, b = registered_roots
    (a / "photos" / "file").write_text("data")
    (b / "photos" / "file").write_text("data")
    registry = CloneRegistry(tmp_path / "state.sqlite3")
    registry.create("Photos")
    for root in (a, b):
        registry.add_member("Photos", root, root / "photos")
    moved = False

    def disconnect(label, checked, hashed, reused):
        nonlocal moved
        if label.startswith("b ") and checked == 1 and not moved:
            shutil.move(b, tmp_path / "disconnected")
            moved = True

    with pytest.raises(CloneError, match="Cannot access|changed"):
        compare_set(registry, "Photos", progress=disconnect)
    assert registry.conn.execute("SELECT COUNT(*) FROM clone_entries").fetchone()[0] == 0
    registry.close()


def test_compare_stops_if_file_changes_before_hashing(tmp_path, registered_roots, monkeypatch):
    a, b = registered_roots
    (a / "photos" / "file").write_text("original")
    (b / "photos" / "file").write_text("original")
    registry = CloneRegistry(tmp_path / "state.sqlite3")
    registry.create("Photos")
    for root in (a, b):
        registry.add_member("Photos", root, root / "photos")
    original_hash = clone_compare._hash_file

    def change_file(path, expected, progress):
        path.write_text("changed contents")
        return original_hash(path, expected, progress)

    monkeypatch.setattr(clone_compare, "_hash_file", change_file)
    with pytest.raises(CloneError, match="File changed"):
        compare_set(registry, "Photos")
    assert registry.conn.execute("SELECT COUNT(*) FROM clone_entries").fetchone()[0] == 0
    registry.close()


def test_reconcile_plans_and_applies_missing_regular_files(tmp_path, registered_roots):
    a, b = registered_roots
    (a / "photos" / "missing-on-b").write_text("restore me")

    registry = CloneRegistry(tmp_path / "state.sqlite3")
    registry.create("Photos")
    for root in (a, b):
        registry.add_member("Photos", root, root / "photos")

    plan = clone_reconcile.plan_set(registry, "Photos", full=True)
    assert plan.differing == 1
    assert len(plan.missing_actions) == 1
    assert plan.missing_actions[0].path == "missing-on-b"
    assert not plan.conflict_paths

    queued, pending = clone_reconcile.apply_plan(registry, plan)
    assert queued == 1
    assert pending == 0
    assert (b / "photos" / "missing-on-b").read_text() == "restore me"

    comparison = clone_reconcile.verify_set(registry, "Photos", full=True)
    assert sum(1 for _ in comparison.differences()) == 0
    registry.close()
