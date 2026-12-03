from pathlib import Path

import pytest

from simtradedata.utils.directory_publication import directory_publication, recover_directory


def test_interrupted_rename_recovers_at_the_deterministic_path(tmp_path):
    target = tmp_path / "published"
    target.mkdir()
    (target / "manifest.json").write_bytes(b"verified old package")
    target.rename(tmp_path / ".published.previous")  # Simulate a kill between renames.
    recover_directory(target)
    assert (target / "manifest.json").read_bytes() == b"verified old package"


def test_failed_promotion_or_commit_restores_previous_package(tmp_path, monkeypatch):
    target, prepared = tmp_path / "published", tmp_path / "prepared"
    for root, content in [(target, b"old"), (prepared, b"new")]:
        root.mkdir()
        (root / "manifest.json").write_bytes(content)
    with pytest.raises(ValueError):
        with directory_publication(prepared, target):
            assert (target / "manifest.json").read_bytes() == b"new"
            raise ValueError("database commit failed")
    assert (target / "manifest.json").read_bytes() == b"old"
    prepared.mkdir()
    original = Path.rename
    def fail(path, destination):
        if path == prepared:
            raise OSError("promotion failed")
        return original(path, destination)
    monkeypatch.setattr(Path, "rename", fail)
    with pytest.raises(OSError):
        with directory_publication(prepared, target):
            pass
    assert (target / "manifest.json").read_bytes() == b"old"
