"""Batch publication and rollback using disposable launch directories."""

import json
from pathlib import Path
import stat

import pytest

from mcpanel.core import launch_dirs


@pytest.fixture
def batch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path, Path, str]:
    monkeypatch.setattr(launch_dirs, "DATA_DIR", tmp_path)
    monkeypatch.setattr(launch_dirs, "LAUNCH_DIRS_DIR", tmp_path / "launch_dirs")
    monkeypatch.setattr(launch_dirs, "UPLOADS_DIR", tmp_path / "uploads")
    pack = tmp_path / "launch_dirs" / "Pack"
    (pack / "config").mkdir(parents=True)
    (pack / "config" / "A.txt").write_text("original A")
    (pack / "config" / "A.txt").chmod(0o640)
    (pack / "config" / "b.txt").write_text("original B")
    (pack / "launch.json").write_text('{"name":"Pack", "files": [], "warnings":["old"]}\n')
    session_id = "1" * 32
    session = tmp_path / "uploads" / session_id
    source = session / "files"
    (source / "config").mkdir(parents=True)
    (source / "config" / "a.txt").write_text("replacement A")
    (source / "config" / "b.txt").write_text("replacement B")
    (source / "config" / "nested").mkdir()
    (source / "config" / "nested" / "new.txt").write_text("addition")
    return tmp_path, pack, session, session_id


def snapshot(root: Path) -> dict:
    return {
        str(path.relative_to(root)): (
            path.read_bytes() if path.is_file() else None,
            stat.S_IMODE(path.stat().st_mode),
        )
        for path in root.rglob("*")
    }


def test_second_staging_copy_failure_leaves_destination_intact(
    batch: tuple[Path, Path, Path, str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, pack, session, session_id = batch
    before = snapshot(pack)
    original_copy = launch_dirs.shutil.copyfile
    copies = []

    def fail_second_source(source: Path, target: Path, **kwargs: object) -> Path:
        if Path(source).is_relative_to(session):
            copies.append(target)
            if len(copies) == 2:
                raise OSError("staging")
        return original_copy(source, target, **kwargs)

    monkeypatch.setattr(launch_dirs.shutil, "copyfile", fail_second_source)
    with pytest.raises(OSError, match="staging"):
        launch_dirs.add_files_to_launch_dir(session_id, "Pack", replace_files=True)
    assert len(copies) == 2
    assert snapshot(pack) == before
    assert session.exists()
    assert not list((root / "launch_dirs").glob(".adding-*"))


@pytest.mark.parametrize("failure", ["publish", "manifest_write", "manifest_publish"])
def test_failed_publish_restores_files_and_manifest(
    batch: tuple[Path, Path, Path, str], monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    root, pack, session, session_id = batch
    before = snapshot(pack)
    original_replace = launch_dirs.os.replace
    original_write = Path.write_text
    published = []

    def replace(source: Path, target: Path) -> None:
        source = Path(source)
        if source.parent.name == "staged":
            published.append(target)
            if failure == "publish" and len(published) == 2:
                raise OSError("publish")
        if failure == "manifest_publish" and source.name == "manifest.json":
            raise OSError("manifest_publish")
        original_replace(source, target)

    def write(path: Path, content: str, **kwargs: object) -> int:
        if failure == "manifest_write" and path.name == "manifest.json":
            raise OSError("manifest_write")
        return original_write(path, content, **kwargs)

    monkeypatch.setattr(launch_dirs.os, "replace", replace)
    monkeypatch.setattr(Path, "write_text", write)
    with pytest.raises(OSError, match="publish|manifest"):
        launch_dirs.add_files_to_launch_dir(session_id, "Pack", replace_files=True)
    assert published
    assert snapshot(pack) == before
    assert session.exists()
    assert not list((root / "launch_dirs").glob(".adding-*"))


def test_failed_rollback_keeps_recovery_files(
    batch: tuple[Path, Path, Path, str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, pack, session, session_id = batch
    original_replace = launch_dirs.os.replace

    def fail_publish_and_rollback(source: Path, target: Path) -> None:
        source = Path(source)
        if source.name == "manifest.json" or source.parent.name == "originals":
            raise OSError("rollback")
        original_replace(source, target)

    monkeypatch.setattr(launch_dirs.os, "replace", fail_publish_and_rollback)
    with pytest.raises(launch_dirs.LaunchDirError, match="Recovery files are kept at") as error:
        launch_dirs.add_files_to_launch_dir(session_id, "Pack", replace_files=True)
    recovery, = (root / "launch_dirs").glob(".adding-*")
    assert str(recovery) in str(error.value)
    originals = {path.read_bytes() for path in (recovery / "originals").iterdir()}
    assert originals == {b"original A", b"original B"}
    journal = json.loads((recovery / "journal.json").read_text())
    assert journal["directory"] == "Pack"
    saved_paths = {
        item["original"]: (recovery / item["backup"]).read_bytes()
        for item in journal["files"] if item["backup"] is not None
    }
    assert saved_paths == {"config/A.txt": b"original A", "config/b.txt": b"original B"}
    assert session.exists()


def test_successful_batch_preserves_modes_and_updates_manifest(
    batch: tuple[Path, Path, Path, str],
) -> None:
    root, pack, session, session_id = batch
    manifest = launch_dirs.add_files_to_launch_dir(session_id, "Pack", replace_files=True)
    assert (pack / "config" / "a.txt").read_text() == "replacement A"
    assert not (pack / "config" / "A.txt").exists()
    assert stat.S_IMODE((pack / "config" / "a.txt").stat().st_mode) == 0o640
    assert (pack / "config" / "b.txt").read_text() == "replacement B"
    assert (pack / "config" / "nested" / "new.txt").read_text() == "addition"
    assert manifest["file_count_added"] == manifest["file_count"] == 3
    assert manifest["warnings"] == ["old"]
    assert json.loads((pack / "launch.json").read_text()) == manifest
    assert not session.exists()
    assert not list((root / "launch_dirs").glob(".adding-*"))
