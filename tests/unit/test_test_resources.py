"""Issue #56 regressions: pinned tmp retention policy and inode admission.

The retention pin (``tmp_path_retention_policy = "failed"``) and the
session-start inode admission gate in ``tests/conftest.py`` exist because the
unit suite allocates ~170k filesystem entries per session and the pytest
default retention policy ("all", keep=3) multiplied that into ~500k retained
inodes on inode-constrained tmpfs. These tests fail if either control is
silently removed.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from conftest import MIN_FREE_INODES, inode_admission_failure

# Field order: f_bsize, f_frsize, f_blocks, f_bfree, f_bavail, f_files,
# f_ffree, f_favail, f_flag, f_namemax (statvfs(3)).
_FIELDS = (4096, 4096, 100, 100, 100, 100, 100, 100, 0, 255)


def _statvfs(*, f_files: int, f_favail: int) -> os.statvfs_result:
    fields = list(_FIELDS)
    fields[5] = f_files
    fields[7] = f_favail
    return os.statvfs_result(tuple(fields))


def test_retention_policy_is_pinned_to_failed(pytestconfig: pytest.Config) -> None:
    """A green session must remove its whole tmp_path basetemp; a failing
    session keeps its numbered directory as bounded debug residue
    (tmp_path_retention_count default 3). The default "all" policy retains
    every session within a 3-day lock window, which multiplied this suite's
    ~170k-inode session footprint into ~500k retained inodes on tmpfs."""
    assert pytestconfig.getini("tmp_path_retention_policy") == "failed"


def test_admission_blocks_below_inode_threshold(tmp_path: Path) -> None:
    """One inode below the floor must refuse with the environment
    classification prefix and actionable wording (deterministic fault
    injection; the shared host is never driven to real ENOSPC)."""
    fake = _statvfs(f_files=1_048_576, f_favail=MIN_FREE_INODES - 1)
    refusal = inode_admission_failure(tmp_path, statvfs_fn=lambda _path: fake)
    assert refusal is not None
    assert refusal.startswith("ENVIRONMENT-ADMISSION:")
    assert str(MIN_FREE_INODES) in refusal


def test_admission_passes_at_threshold_boundary(tmp_path: Path) -> None:
    """Exactly the floor (inclusive) is enough headroom for one session."""
    fake = _statvfs(f_files=1_048_576, f_favail=MIN_FREE_INODES)
    assert inode_admission_failure(tmp_path, statvfs_fn=lambda _path: fake) is None


def test_admission_passes_filesystems_without_inode_limit(tmp_path: Path) -> None:
    """Filesystems that do not report an inode budget (f_files == 0, e.g.
    btrfs dynamic allocation) must never be refused on inode grounds."""
    fake = _statvfs(f_files=0, f_favail=0)
    assert inode_admission_failure(tmp_path, statvfs_fn=lambda _path: fake) is None


def test_admission_gate_is_read_only(tmp_path: Path) -> None:
    """The gate only calls the injected statvfs probe; it must not create,
    delete, or modify anything under the probe root (foreign/active
    resource safety)."""
    fake = _statvfs(f_files=1_048_576, f_favail=MIN_FREE_INODES - 1)
    marker = tmp_path / "foreign-marker.txt"
    marker.write_text("must survive")
    calls: list[str] = []

    def recording_statvfs(path: str) -> os.statvfs_result:
        calls.append(path)
        return fake

    inode_admission_failure(tmp_path, statvfs_fn=recording_statvfs)
    assert marker.read_text() == "must survive"
    assert len(calls) == 1 and calls[0] == str(tmp_path)
