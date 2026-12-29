import errno
import os
import json
import shutil
from pathlib import Path

import pytest
from typer.testing import CliRunner

from dsync import clone_queue, clone_rename
from dsync.cli import app
from dsync.clones import CloneError, CloneRegistry
from dsync.inventory import initialize


@pytest.fixture
def clone_set(tmp_path):
    roots = [tmp_path / name for name in ("a", "b", "c")]
    registry = CloneRegistry(tmp_path / "state.sqlite3")
    registry.create("Photos")
    for root in roots:
        root.mkdir()
        (root / "photos").mkdir()
        initialize(root, root.name)
        registry.add_member("Photos", root, root / "photos")
    (roots[0] / "photos" / "new.bin").write_bytes(b"example contents")
    yield registry, roots
    registry.close()


def test_queue_copy_skips_offline_then_resumes(clone_set, tmp_path):
    registry, roots = clone_set
    job = clone_queue.add_file(registry, "Photos", 1, "new.bin")
    shutil.move(roots[2], tmp_path / "offline")
    messages = []
    assert clone_queue.apply_job(registry, job, messages.append) == 1
    assert (roots[1] / "photos" / "new.bin").read_bytes() == b"example contents"
    assert any("Pending c:" in message for message in messages)
    shutil.move(tmp_path / "offline", roots[2])
    assert clone_queue.apply_job(registry, job) == 0
    assert (roots[2] / "photos" / "new.bin").read_bytes() == b"example contents"
    assert all(row["status"] == "completed" for row in clone_queue.targets(registry, job))


def test_queue_never_overwrites_different_target(clone_set):
    registry, roots = clone_set
    job = clone_queue.add_file(registry, "Photos", 1, "new.bin")
    (roots[1] / "photos" / "new.bin").write_text("keep this")
    with pytest.raises(CloneError, match="different contents"):
        clone_queue.apply_job(registry, job)
    assert (roots[1] / "photos" / "new.bin").read_text() == "keep this"
    assert clone_queue.targets(registry, job)[0]["status"] == "pending"


def test_queue_rejects_source_or_member_changed_since_comparison(clone_set):
    registry, roots = clone_set
    member = registry.members("Photos")[0]
    with pytest.raises(CloneError, match="membership changed"):
        clone_queue.add_file(registry, "Photos", 1, "new.bin", expected_member=("other", "."))
    with pytest.raises(CloneError, match="changed since comparison"):
        clone_queue.add_file(registry, "Photos", 1, "new.bin",
                             expected_member=(member["drive_id"], member["relative_path"]),
                             expected_digest="0" * 64)
    assert clone_queue.jobs(registry) == []
    assert not (roots[1] / "photos" / "new.bin").exists()


def test_queue_rechecks_expected_members_inside_write_transaction(clone_set, tmp_path):
    registry, roots = clone_set
    expected = tuple((member["drive_id"], member["relative_path"]) for member in registry.members("Photos"))
    extra = tmp_path / "extra"
    extra.mkdir()
    initialize(extra, "extra")
    changed = False

    def add_member():
        nonlocal changed
        if not changed:
            registry.add_member("Photos", extra, extra)
            changed = True

    with pytest.raises(CloneError, match="membership changed"):
        clone_queue.add_file(registry, "Photos", 1, "new.bin", progress=add_member, expected_members=expected)
    assert changed
    assert clone_queue.jobs(registry) == []
    assert not (roots[1] / "photos" / "new.bin").exists()


def test_queue_schema_migrates_existing_file_jobs(clone_set):
    registry, _ = clone_set
    registry.conn.executescript("""
        CREATE TABLE clone_jobs (
            id TEXT PRIMARY KEY, set_id TEXT NOT NULL REFERENCES clone_sets(id),
            source_drive TEXT NOT NULL, source_member TEXT NOT NULL,
            path TEXT NOT NULL, size INTEGER NOT NULL, digest TEXT NOT NULL
        );
    """)
    clone_queue._schema(registry)
    columns = {row["name"] for row in registry.conn.execute("PRAGMA table_info(clone_jobs)")}
    assert "kind" in columns


def test_queue_refuses_changed_source(clone_set):
    registry, roots = clone_set
    job = clone_queue.add_file(registry, "Photos", 1, "new.bin")
    (roots[0] / "photos" / "new.bin").write_bytes(b"changed contents")
    with pytest.raises(CloneError, match="Source file changed"):
        clone_queue.apply_job(registry, job)
    assert not (roots[1] / "photos" / "new.bin").exists()


def test_queue_refuses_changed_source_even_if_targets_match(clone_set):
    registry, roots = clone_set
    job = clone_queue.add_file(registry, "Photos", 1, "new.bin")
    for root in roots[1:]:
        (root / "photos" / "new.bin").write_bytes(b"example contents")
    (roots[0] / "photos" / "new.bin").write_bytes(b"changed contents")
    with pytest.raises(CloneError, match="Source file changed"):
        clone_queue.apply_job(registry, job)
    assert all(row["status"] == "pending" for row in clone_queue.targets(registry, job))


def test_queue_resumes_partial_copy(clone_set):
    registry, roots = clone_set
    job = clone_queue.add_file(registry, "Photos", 1, "new.bin")
    target = clone_queue.targets(registry, job)[0]
    directory = roots[1] / ".dsync" / "partials"
    directory.mkdir()
    (directory / (target["id"] + ".partial")).write_bytes(b"example")
    assert clone_queue.apply_job(registry, job) == 0
    assert (roots[1] / "photos" / "new.bin").read_bytes() == b"example contents"
    assert not (directory / (target["id"] + ".partial")).exists()


def test_queue_recovers_after_publish_before_journal_update(clone_set, monkeypatch):
    registry, roots = clone_set
    job = clone_queue.add_file(registry, "Photos", 1, "new.bin")
    original_link = os.link

    def interrupt(*args, **kwargs):
        original_link(*args, **kwargs)
        raise OSError("simulated interruption")

    monkeypatch.setattr(clone_queue.os, "link", interrupt)
    with pytest.raises(CloneError, match="simulated interruption"):
        clone_queue.apply_job(registry, job)
    assert (roots[1] / "photos" / "new.bin").read_bytes() == b"example contents"
    assert clone_queue.targets(registry, job)[0]["status"] == "pending"
    monkeypatch.setattr(clone_queue.os, "link", original_link)
    assert clone_queue.apply_job(registry, job) == 0
    assert list((roots[1] / ".dsync" / "partials").iterdir()) == []


def test_queue_keeps_partial_if_target_cannot_publish_atomically(clone_set, monkeypatch):
    registry, roots = clone_set
    job = clone_queue.add_file(registry, "Photos", 1, "new.bin")
    original_link = os.link

    def unsupported(*args, **kwargs):
        raise OSError(errno.EOPNOTSUPP, "Hard links unsupported")

    monkeypatch.setattr(clone_queue.os, "link", unsupported)
    with pytest.raises(CloneError, match="Hard links unsupported"):
        clone_queue.apply_job(registry, job)
    assert not (roots[1] / "photos" / "new.bin").exists()
    assert clone_queue.targets(registry, job)[0]["status"] == "pending"
    monkeypatch.setattr(clone_queue.os, "link", original_link)
    assert clone_queue.apply_job(registry, job) == 0


def test_queue_survives_database_reopen(clone_set, tmp_path):
    registry, roots = clone_set
    job = clone_queue.add_file(registry, "Photos", 1, "new.bin")
    reopened = CloneRegistry(tmp_path / "state.sqlite3")
    try:
        assert clone_queue.apply_job(reopened, job) == 0
        assert (roots[2] / "photos" / "new.bin").read_bytes() == b"example contents"
    finally:
        reopened.close()


def test_queue_rejects_destination_created_during_copy(clone_set, monkeypatch):
    registry, roots = clone_set
    job = clone_queue.add_file(registry, "Photos", 1, "new.bin")
    original_link = os.link

    def competing_file(source, destination, **kwargs):
        fd = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=kwargs["dst_dir_fd"])
        with os.fdopen(fd, "w") as stream:
            stream.write("keep")
        original_link(source, destination, **kwargs)

    monkeypatch.setattr(clone_queue.os, "link", competing_file)
    with pytest.raises(CloneError, match="nothing was overwritten"):
        clone_queue.apply_job(registry, job)
    assert (roots[1] / "photos" / "new.bin").read_text() == "keep"


def test_queue_rejects_partial_changed_during_verification(clone_set, monkeypatch):
    registry, roots = clone_set
    job = clone_queue.add_file(registry, "Photos", 1, "new.bin")
    original_digest = clone_queue._digest_stream

    def change_after_read(stream, total, progress):
        digest = original_digest(stream, total, progress)
        stream.seek(0)
        stream.write(b"X")
        stream.flush()
        return digest

    monkeypatch.setattr(clone_queue, "_digest_stream", change_after_read)
    with pytest.raises(CloneError, match="Destination verification failed"):
        clone_queue.apply_job(registry, job)
    assert not (roots[1] / "photos" / "new.bin").exists()


def test_queue_prevents_concurrent_local_execution(clone_set, tmp_path):
    registry, _ = clone_set
    other = CloneRegistry(tmp_path / "state.sqlite3")
    try:
        with clone_queue.job_lock(registry):
            with pytest.raises(CloneError, match="Another clone job"):
                with clone_queue.job_lock(other):
                    pass
    finally:
        other.close()


def test_queue_rejects_traversal_and_symlinked_destination(clone_set, tmp_path):
    registry, roots = clone_set
    with pytest.raises(CloneError, match="Unsafe file path"):
        clone_queue.add_file(registry, "Photos", 1, "../outside")
    (roots[0] / "photos" / "nested").mkdir()
    (roots[0] / "photos" / "nested" / "file").write_text("data")
    job = clone_queue.add_file(registry, "Photos", 1, "nested/file")
    outside = tmp_path / "outside"
    outside.mkdir()
    (roots[1] / "photos" / "nested").symlink_to(outside, target_is_directory=True)
    with pytest.raises(CloneError, match="Cannot copy"):
        clone_queue.apply_job(registry, job)
    assert not (outside / "file").exists()


def test_queue_cli_requires_confirmation(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    roots = [tmp_path / "a", tmp_path / "b"]
    runner = CliRunner()
    assert runner.invoke(app, ["clones", "create", "Photos"]).exit_code == 0
    for root in roots:
        root.mkdir()
        (root / "photos").mkdir()
        initialize(root, root.name)
        assert runner.invoke(app, ["clones", "add", "Photos", str(root), str(root / "photos")]).exit_code == 0
    (roots[0] / "photos" / "new.bin").write_text("data")
    added = runner.invoke(app, ["clones", "queue-add", "Photos", "1", "new.bin"])
    assert added.exit_code == 0, added.output
    assert not (roots[1] / "photos" / "new.bin").exists()
    registry = CloneRegistry(Path.home() / ".local/share/dsync/clones.sqlite3")
    job = clone_queue.jobs(registry)[0]["id"]
    registry.close()
    declined = runner.invoke(app, ["clones", "queue-apply", job], input="n\n")
    assert declined.exit_code == 0
    assert not (roots[1] / "photos" / "new.bin").exists()
    accepted = runner.invoke(app, ["clones", "queue-apply", job], input="y\n")
    assert accepted.exit_code == 0, accepted.output
    assert (roots[1] / "photos" / "new.bin").read_text() == "data"


def test_queue_export_import_remaps_and_rechecks_completed_targets(clone_set, tmp_path):
    registry, roots = clone_set
    job = clone_queue.add_file(registry, "Photos", 1, "new.bin")
    assert clone_queue.apply_job(registry, job) == 0
    definitions = tmp_path / "sets.json"
    portable = tmp_path / "jobs.json"
    registry.export_file(definitions)
    clone_queue.export_jobs(registry, portable)
    assert str(roots[0]) not in portable.read_text()
    other = CloneRegistry(tmp_path / "other" / "state.sqlite3")
    other.import_file(definitions)
    clone_queue.import_jobs(other, portable)
    assert all(row["status"] == "pending" for row in clone_queue.targets(other, job))
    for root in roots:
        other.map_drive(root)
    assert clone_queue.apply_job(other, job) == 0
    clone_queue.import_jobs(other, portable)
    assert all(row["status"] == "completed" for row in clone_queue.targets(other, job))
    other.close()


def test_queue_import_rejects_bad_paths_and_conflicts_atomically(clone_set, tmp_path):
    registry, _ = clone_set
    job = clone_queue.add_file(registry, "Photos", 1, "new.bin")
    portable = tmp_path / "jobs.json"
    clone_queue.export_jobs(registry, portable)
    data = json.loads(portable.read_text())
    data["jobs"][0]["path"] = "../outside"
    portable.write_text(json.dumps(data))
    with pytest.raises(CloneError, match="Unsafe file path"):
        clone_queue.import_jobs(registry, portable)
    assert clone_queue.jobs(registry)[0]["id"] == job


def test_cancel_queue_preserves_completed_copies_and_partials(clone_set, tmp_path):
    registry, roots = clone_set
    job = clone_queue.add_file(registry, "Photos", 1, "new.bin")
    remaining = clone_queue.targets(registry, job)[-1]
    partial_dir = roots[2] / ".dsync" / "partials"
    partial_dir.mkdir()
    (partial_dir / (remaining["id"] + ".partial")).write_bytes(b"partial")
    roots[2].rename(tmp_path / "offline")
    assert clone_queue.apply_job(registry, job) == 1
    partial = tmp_path / "offline" / ".dsync" / "partials" / (remaining["id"] + ".partial")
    clone_queue.cancel_job(registry, job)
    assert (roots[1] / "photos" / "new.bin").read_bytes() == b"example contents"
    assert partial.read_bytes() == b"partial"
    assert {row["status"] for row in clone_queue.targets(registry, job)} == {"completed", "cancelled"}
    assert clone_queue.jobs(registry)[0]["pending"] == 0
    assert clone_queue.jobs(registry)[0]["cancelled"]
    with pytest.raises(CloneError, match="cancelled"):
        clone_queue.apply_job(registry, job)
    with pytest.raises(CloneError, match="already cancelled"):
        clone_queue.cancel_job(registry, job)
    roots[2] = tmp_path / "offline"
    registry.map_drive(roots[2])
    assert not (roots[2] / "photos" / "new.bin").exists()
    clone_rename.inspect_file_rename(registry, "Photos", 1, "new.bin", "renamed.bin")


def test_cancellation_snapshot_requires_acceptance_and_blocks_stale_jobs(clone_set, tmp_path):
    registry, roots = clone_set
    job = clone_queue.add_file(registry, "Photos", 1, "new.bin")
    definitions = tmp_path / "sets.json"
    active_export = tmp_path / "active.json"
    cancelled_export = tmp_path / "cancelled.json"
    registry.export_file(definitions)
    clone_queue.export_jobs(registry, active_export)
    clone_queue.cancel_job(registry, job)
    clone_queue.export_jobs(registry, cancelled_export)
    data = json.loads(cancelled_export.read_text())
    assert data["version"] == 3 and data["cancelled_jobs"] == [job] and data["jobs"] == []

    other = CloneRegistry(tmp_path / "other" / "state.sqlite3")
    try:
        other.import_file(definitions)
        clone_queue.import_jobs(other, active_export)
        with pytest.raises(CloneError, match="accept-cancellations"):
            clone_queue.import_jobs(other, cancelled_export)
        assert all(row["status"] == "pending" for row in clone_queue.targets(other, job))
        clone_queue.import_jobs(other, cancelled_export, accept_cancellations=True)
        assert all(row["status"] == "cancelled" for row in clone_queue.targets(other, job))
        with pytest.raises(CloneError, match="refusing stale"):
            clone_queue.import_jobs(other, active_export)
        for root in roots:
            other.map_drive(root)
        with pytest.raises(CloneError, match="cancelled"):
            clone_queue.apply_job(other, job)
    finally:
        other.close()
    empty = CloneRegistry(tmp_path / "empty" / "state.sqlite3")
    try:
        empty.import_file(definitions)
        clone_queue.import_jobs(empty, cancelled_export, accept_cancellations=True)
        with pytest.raises(CloneError, match="refusing stale"):
            clone_queue.import_jobs(empty, active_export)
        assert clone_queue.jobs(empty) == []
    finally:
        empty.close()


def test_cancellation_import_is_atomic_and_legacy_snapshots_are_supported(clone_set, tmp_path):
    registry, _ = clone_set
    job = clone_queue.add_file(registry, "Photos", 1, "new.bin")
    portable = tmp_path / "jobs.json"
    clone_queue.export_jobs(registry, portable)
    data = json.loads(portable.read_text())
    legacy = dict(data, version=1)
    legacy.pop("cancelled_jobs")
    portable.write_text(json.dumps(legacy))
    clone_queue.import_jobs(registry, portable)
    data["cancelled_jobs"] = [job]
    portable.write_text(json.dumps(data))
    with pytest.raises(CloneError, match="both a job and its cancellation"):
        clone_queue.import_jobs(registry, portable, accept_cancellations=True)
    assert clone_queue.jobs(registry)[0]["pending"] == 2
    clone_queue.cancel_job(registry, job)
    other_id = "0" * 32
    data["cancelled_jobs"] = [other_id]
    portable.write_text(json.dumps(data))
    with pytest.raises(CloneError, match="refusing stale"):
        clone_queue.import_jobs(registry, portable, accept_cancellations=True)
    assert registry.conn.execute(
        "SELECT 1 FROM clone_job_cancellations WHERE job_id=?", (other_id,)
    ).fetchone() is None


def test_queue_cancel_cli_requires_confirmation(clone_set, tmp_path, monkeypatch):
    registry, roots = clone_set
    job = clone_queue.add_file(registry, "Photos", 1, "new.bin")
    monkeypatch.setattr("dsync.cli._registry", lambda: CloneRegistry(tmp_path / "state.sqlite3"))
    runner = CliRunner()
    declined = runner.invoke(app, ["clones", "queue-cancel", job], input="n\n")
    assert declined.exit_code == 0 and not clone_queue.jobs(registry)[0]["cancelled"]
    accepted = runner.invoke(app, ["clones", "queue-cancel", job], input="y\n")
    assert accepted.exit_code == 0, accepted.output
    assert "No files were removed" in accepted.output
    assert clone_queue.jobs(registry)[0]["cancelled"]
    assert (roots[0] / "photos" / "new.bin").read_bytes() == b"example contents"
    portable = tmp_path / "cancelled.json"
    clone_queue.export_jobs(registry, portable)
    declined_import = runner.invoke(app, ["clones", "queue-import", str(portable)])
    assert declined_import.exit_code == 1 and "--accept-cancellations" in declined_import.output
    accepted_import = runner.invoke(app, ["clones", "queue-import", str(portable), "--accept-cancellations"])
    assert accepted_import.exit_code == 0, accepted_import.output
