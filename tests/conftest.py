from __future__ import annotations

import os
import re
import shutil
import sys
import tempfile
import time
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

# Issue #56 corrective round: pytest's shared per-user root
# (``/tmp/pytest-of-<user>``) is NOT a project ownership boundary — its
# cleanup classifies directories only by prefix, numbering and lock expiry,
# so a green mikrus-mcp session could prune directories created by any other
# same-UID consumer. Every session therefore runs inside a repo-namespaced
# wrapper root created by (and owned by) that exact session. Recovery may
# only ever reclaim these exactly named wrappers, never the shared root.
SESSION_TEMPROOT_PREFIX = "mikrus-mcp-pytest-"

# pytest-owned structures inside our wrapper: the per-user intermediate
# ``pytest-of-<user>`` directory and numbered ``pytest-<digits>`` residue.
_PYTEST_OF_RE = re.compile(r"pytest-of-.+")
_NUMBERED_RE = re.compile(r"pytest-\d+")

_session_temproot: Path | None = None
_session_temproot_created = False


def install_session_temproot() -> Path | None:
    """Create this session's owned temporary root and point pytest's
    ``PYTEST_DEBUG_TEMPROOT`` at it.

    Skipped when an explicit override already exists (a user-provided
    ``PYTEST_DEBUG_TEMPROOT`` is respected untouched) — an explicit
    ``--basetemp`` bypasses the temproot entirely and is handled by the
    admission gate instead. Ownership is established at creation by this
    exact process; the wrapper is removed at session finish only while it
    holds no retained numbered directories (see
    :func:`release_session_temproot`).
    """
    global _session_temproot, _session_temproot_created
    if _session_temproot is not None or os.environ.get("PYTEST_DEBUG_TEMPROOT"):
        return None
    base = Path(tempfile.gettempdir())
    stamp = int(time.time())
    wrapper: Path | None = None
    for attempt in range(8):
        # Short suffix keeps the documented identity readable; collisions
        # (same pid within the same second — possible for fast nested
        # sessions) shift the epoch forward instead of adopting anything.
        candidate = base / f"{SESSION_TEMPROOT_PREFIX}{os.getpid()}-{stamp + attempt}"
        if candidate.exists() or candidate.is_symlink():
            continue
        wrapper = candidate
        break
    if wrapper is None:
        return None
    wrapper.mkdir(mode=0o700)
    os.environ["PYTEST_DEBUG_TEMPROOT"] = str(wrapper)
    _session_temproot = wrapper
    _session_temproot_created = True
    return wrapper


def release_session_temproot() -> bool:
    """Remove this session's own wrapper root after pytest's finish-time
    cleanup, and only while its contents are exactly what this session's
    pytest lifecycle may have produced: the ``pytest-of-<user>`` structure
    pytest itself created under our temproot (empty of retained residue),
    the ``pytest-current`` symlink, or nothing. A retained numbered
    directory (debug residue of a failing or interrupted session) keeps
    the wrapper. Any unrecognized entry, a substituted symlink path, or an
    unreadable wrapper refuses the cleanup fail-closed — nothing is
    mutated in those cases. Returns ``True`` when the wrapper was removed
    (re-verified via ``exists`` readback)."""
    global _session_temproot_created
    wrapper = _session_temproot
    if wrapper is None or not _session_temproot_created:
        return False
    try:
        for entry in wrapper.iterdir():
            if entry.name == "pytest-current" and entry.is_symlink():
                continue
            if entry.is_dir() and _PYTEST_OF_RE.fullmatch(entry.name):
                for _root, dirs, files in os.walk(entry, followlinks=False):
                    if any(_NUMBERED_RE.fullmatch(d) for d in dirs):
                        return False  # retained debug residue: keep wrapper
                    unknown = [
                        f for f in files if not _NUMBERED_RE.fullmatch(f) and not f.startswith(".")
                    ]
                    if unknown:
                        return False  # unrecognized content: fail closed
                continue
            return False  # unknown-owned entry: refuse, mutate nothing
    except OSError:
        return False
    if wrapper.is_symlink() or not wrapper.is_dir():
        # Identity mismatch: never follow a substituted path.
        return False
    shutil.rmtree(wrapper, ignore_errors=True)
    _session_temproot_created = False
    return not wrapper.exists()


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
            "retained mikrus-mcp-pytest-* session roots you own under "
            "this filesystem's temporary root, or run on a filesystem "
            "with more inode headroom. This is an environment "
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
    # Admission passed: establish the owned temporary boundary before any
    # fixture can materialize pytest's shared per-user root.
    install_session_temproot()


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    # trylast: runs after the tmpdir plugin's sessionfinish, which (on a
    # green session) already removed the numbered basetemp. The wrapper is
    # then empty of pytest-* entries and provably ours, so it is removed;
    # retained debug residue of a failing/interrupted session keeps it.
    release_session_temproot()
