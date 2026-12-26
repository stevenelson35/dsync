import json
import os
import shutil
from pathlib import Path

import pytest
from typer.testing import CliRunner

from dsync.cli import app
from dsync.inventory import InventoryError, initialize, marker, scan
from dsync.sync import _rsync_command

runner = CliRunner()


@pytest.fixture(autouse=True)
def separate_test_filesystems(monkeypatch):
    monkeypatch.setattr("dsync.sync._device", lambda path: hash(str(Path(path).resolve())))
    monkeypatch.setattr("dsync.sync._filesystem", lambda path: ("ext4", "/dev/test"))


def invoke(*args: str, exit_code: int = 0, input: str | None = None):
    result = runner.invoke(app, list(args), input=input)
    assert result.exit_code == exit_code, result.output + repr(result.exception)
    return result


def drives(tmp_path: Path) -> tuple[Path, Path]:
    source, target = tmp_path / "source", tmp_path / "target"
    source.mkdir()
    target.mkdir()
    initialize(source, "archive-a")
    initialize(target, "archive-b")
    return source, target


def test_initialize_creates_unique_drive_markers(tmp_path):
    source, target = drives(tmp_path)
    assert marker(source)["name"] == "archive-a"
    assert marker(source)["id"] != marker(target)["id"]
    assert (source / ".dsync/inventory.sqlite3").is_file()
    with pytest.raises(InventoryError, match="already registered"):
        initialize(source, "renamed")


def test_incremental_scan_reuses_unchanged_hash_and_full_detects_corruption(tmp_path):
    source, _ = drives(tmp_path)
    photo = source / "photo.jpg"
    photo.write_bytes(b"first image bytes")
    first = scan(source)
    assert first.hashed == 1 and first.added == 1

    second = scan(source)
    assert second.hashed == 0 and second.reused == 1

    stat = photo.stat()
    photo.write_bytes(b"other image bytes")
    os.utime(photo, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    unchanged = scan(source)
    assert unchanged.hashed == 0
    detected = scan(source, full=True)
    assert detected.hashed == 1 and detected.changed == 1


def test_scan_removes_missing_files_and_excludes_metadata(tmp_path):
    source, _ = drives(tmp_path)
    kept = source / "nested/photo.jpg"
    kept.parent.mkdir()
    kept.write_bytes(b"photo")
    scan(source)
    kept.unlink()
    result = scan(source)
    assert result.removed == 1
    assert not any(path.startswith(".dsync") for path in result.__dict__.keys())


def test_compare_reports_missing_extra_and_different_files(tmp_path):
    source, target = drives(tmp_path)
    (source / "same.txt").write_text("same")
    (target / "same.txt").write_text("same")
    (source / "missing.txt").write_text("source")
    (target / "extra.txt").write_text("target")
    (source / "different.bin").write_bytes(b"source")
    (target / "different.bin").write_bytes(b"target")
    invoke("scan", str(source))
    invoke("scan", str(target))

    result = invoke("compare", str(source), str(target), "--paths", exit_code=2)

    assert "MISSING\tmissing.txt" in result.output
    assert "EXTRA\textra.txt" in result.output
    assert "DIFFERENT\tdifferent.bin" in result.output


def test_sync_is_dry_run_by_default_then_applies_and_verifies(tmp_path):
    source, target = drives(tmp_path)
    (source / "new.txt").write_text("new")
    invoke("scan", str(source), "--full")

    dry = invoke("sync", str(source), str(target))
    assert "Dry run complete" in dry.output
    assert not (target / "new.txt").exists()

    apply = invoke("sync", str(source), str(target), "--apply")
    assert "Post-sync full checksum verification passed" in apply.output
    assert (target / "new.txt").read_text() == "new"
    assert not (target / ".dsync" / "inventory.sqlite3.part").exists()


def test_delete_requires_confirmation_and_name_match(tmp_path):
    source, target = drives(tmp_path)
    (target / "extra.txt").write_text("extra")
    rejected = invoke(
        "sync", str(source), str(target), "--apply", "--delete",
        input="wrong-name\n", exit_code=1,
    )
    assert "Deletion cancelled" in rejected.output
    assert (target / "extra.txt").exists()

    accepted = invoke(
        "sync", str(source), str(target), "--apply", "--delete",
        input="archive-b\n",
    )
    assert not (target / "extra.txt").exists()
    assert "Post-sync full checksum verification passed" in accepted.output


def test_same_marker_is_refused(tmp_path):
    source, target = drives(tmp_path)
    shutil.copy2(source / ".dsync/drive.json", target / ".dsync/drive.json")
    result = invoke("sync", str(source), str(target), exit_code=1)
    assert "same dsync drive marker" in result.output


def test_sync_refuses_two_roots_on_same_filesystem(tmp_path, monkeypatch):
    source = tmp_path / "source"
    target = tmp_path / "target"
    source.mkdir()
    target.mkdir()
    initialize(source, "one")
    initialize(target, "two")
    monkeypatch.setattr("dsync.sync._device", lambda _path: 1)
    result = invoke("sync", str(source), str(target), exit_code=1)
    assert "same filesystem" in result.output


def test_drvfs_sync_uses_checksums_without_requesting_file_times(tmp_path, monkeypatch):
    source, target = drives(tmp_path)
    monkeypatch.setattr(
        "dsync.sync._filesystem",
        lambda path: ("9p", "D:\\") if Path(path) == target else ("9p", "C:\\"),
    )

    command = _rsync_command(source, target, apply=True, checksum=False, delete=False, verify=True)

    assert "-r" in command
    assert "-rt" not in command
    assert "--checksum" in command


def test_verify_json_report_and_missing_file_failure(tmp_path):
    source, _ = drives(tmp_path)
    photo = source / "photo.jpg"
    photo.write_bytes(b"photo")
    invoke("scan", str(source), "--full")
    report_path = tmp_path / "report.json"
    invoke("verify", str(source), "--full", "--json", str(report_path))
    report = json.loads(report_path.read_text())
    assert report["healthy"] and report["full"] and report["scan"]["scanned"] == 1

    photo.unlink()
    invoke("verify", str(source), exit_code=2)
