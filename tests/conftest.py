from __future__ import annotations

import os
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

# Issue #56: the unit suite allocates roughly 170k filesystem entries in a
# single session (measured on the pinned toolchain at base f4fefbe). tmpfs
# mounts commonly cap inodes near 1M while bytes remain available, so the
# admission check tracks free inodes, not bytes. 262144 is ~1.5x one
# session's measured allocation and leaves headroom for smoke tests and
# concurrent consumers. Deliberate, documented value; pinned by regression.
MIN_FREE_INODES = 262_144


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _existing_ancestor(path: Path) -> Path:
    probe = path
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    return probe


def _explicit_basetemp_filesystem(config: pytest.Config) -> Path | None:
    """Filesystem hosting an explicit ``--basetemp`` when one is configured,
    else ``None``. Resolution mirrors pinned pytest exactly
    (``Path(os.path.abspath(...))`` — process-CWD-relative, deliberately not
    ``resolve()`` and without user/variable expansion), then probes the
    nearest existing ancestor (pytest removes a pre-existing destination at
    session start, so the directory itself may not exist yet)."""
    explicit = getattr(config.option, "basetemp", None)
    if not explicit:
        return None
    root = Path(os.path.abspath(str(explicit)))
    return _existing_ancestor(root)


def _session_basetemp_filesystem() -> Path:
    """Mirror pytest's own default temproot choice for this session."""
    override = os.environ.get("PYTEST_DEBUG_TEMPROOT")
    root = Path(override).resolve() if override else Path(tempfile.gettempdir()).resolve()
    if root.exists():
        return root
    return _existing_ancestor(root)


def inode_admission_failure(
    root: Path,
    *,
    minimum_free_inodes: int = MIN_FREE_INODES,
    statvfs_fn: Callable[[str], os.statvfs_result] = os.statvfs,
) -> str | None:
    """Return a refusal message when the filesystem hosting ``root`` lacks
    inode headroom for one full test session, else ``None``.

    The check never deletes or modifies anything. An unobservable
    filesystem (``statvfs`` failure) refuses fail-closed with the
    environment classification so admission never proceeds on unknown
    state. Filesystems that do not report an inode limit
    (``f_files == 0``, e.g. btrfs dynamic allocation) always pass.
    """
    try:
        observed = statvfs_fn(str(root))
    except OSError as error:
        return (
            "ENVIRONMENT-ADMISSION: cannot observe inode capacity on "
            f"{root} ({error}); refusing to start fail-closed. This is an "
            "environment precondition failure, not a product test failure."
        )
    if observed.f_files == 0:
        return None
    if observed.f_favail < minimum_free_inodes:
        return (
            "ENVIRONMENT-ADMISSION: only "
            f"{observed.f_favail} free inodes on {root} "
            f"(total {observed.f_files}); this suite requires at least "
            f"{minimum_free_inodes} free inodes (one full unit session "
            "allocates ~170k entries on the pinned toolchain). Release "
            "retained pytest temporary directories you own, or run on a "
            "filesystem with more inode headroom. This is an environment "
            "precondition failure, not a product test failure."
        )
    return None


def _admission_refusal(config: pytest.Config) -> str | None:
    """Admission decision for this session: an explicit ``--basetemp``
    always takes precedence over the default temporary root. Filesystem
    discovery failures (unusable temporary directory, unresolvable
    destination) refuse fail-closed with the environment classification
    instead of surfacing as unclassified infrastructure errors."""
    try:
        probe = _explicit_basetemp_filesystem(config)
        if probe is None:
            probe = _session_basetemp_filesystem()
    except OSError as error:
        return (
            "ENVIRONMENT-ADMISSION: cannot determine the effective "
            f"temporary filesystem ({error}); refusing to start "
            "fail-closed. This is an environment precondition failure, "
            "not a product test failure."
        )
    # Looked up at call time so deterministic fault injection (a
    # monkeypatched os.statvfs) reaches the admission decision in-process.
    return inode_admission_failure(probe, statvfs_fn=os.statvfs)


def pytest_configure(config: pytest.Config) -> None:
    if getattr(config.option, "collectonly", False):
        return
    refusal = _admission_refusal(config)
    if refusal is not None:
        pytest.exit(refusal, returncode=4)
