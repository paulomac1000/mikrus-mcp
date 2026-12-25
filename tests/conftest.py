from __future__ import annotations

import os
import re
import shutil
import stat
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
# wrapper root created by (and owned by) that exact session. Ownership is
# bound to the directory's filesystem identity (device + inode) captured at
# creation, not to its pathname. Recovery may only ever reclaim these
# exactly identified wrappers, never the shared root.
SESSION_TEMPROOT_PREFIX = "mikrus-mcp-pytest-"

# pytest-owned structures inside our wrapper: the per-user intermediate
# ``pytest-of-<user>`` directory and numbered ``pytest-<digits>`` residue.
_PYTEST_OF_RE = re.compile(r"pytest-of-.+")
_NUMBERED_RE = re.compile(r"pytest-\d+")

_session_temproot: Path | None = None
_session_temproot_identity: tuple[int, int] | None = None
_session_temproot_generated_override = False


def install_session_temproot() -> Path | None:
    """Create this session's owned temporary root and point pytest's
    ``PYTEST_DEBUG_TEMPROOT`` at it.

    Returns ``None`` — without creating anything — when a temporary-root
    override is already present (an operator- or parent-provided
    ``PYTEST_DEBUG_TEMPROOT`` is respected untouched; the explicit
    ``--basetemp`` path bypasses the temproot entirely and is handled by
    the admission gate instead). Raises ``OSError`` when the owned root
    cannot be established: the caller must refuse to run unisolated.
    Ownership is bound at creation to the directory's filesystem identity
    (device + inode), not to its pathname.
    """
    global _session_temproot, _session_temproot_identity
    global _session_temproot_generated_override
    if _session_temproot is not None or os.environ.get("PYTEST_DEBUG_TEMPROOT"):
        return None
    base = Path(tempfile.gettempdir())
    stamp = int(time.time())
    last_error: OSError | None = None
    for attempt in range(8):
        # Atomic creation: mkdir fails on any race instead of adopting a
        # pre-existing path. A same-pid same-second collision (fast nested
        # sessions) shifts the epoch forward.
        candidate = base / f"{SESSION_TEMPROOT_PREFIX}{os.getpid()}-{stamp + attempt}"
        try:
            candidate.mkdir(mode=0o700)
        except FileExistsError as error:
            last_error = error
            continue
        identity = (candidate.stat().st_dev, candidate.stat().st_ino)
        _session_temproot = candidate
        _session_temproot_identity = identity
        _session_temproot_generated_override = True
        os.environ["PYTEST_DEBUG_TEMPROOT"] = str(candidate)
        return candidate
    raise OSError(
        f"cannot establish owned session temporary root under {base} "
        f"(all candidate names occupied: {last_error})"
    )


def release_session_temproot() -> bool:
    """Remove this session's own wrapper root after pytest's finish-time
    cleanup, and only when every ownership and content check passes.

    Identity: the wrapper's current directory entry (obtained via
    ``lstat`` — symlinks are never followed) must still be the directory
    recorded at creation (same device and inode). A substituted path —
    whether a symlink or a recreated ordinary directory — fails closed.

    Contents: only the structure pytest itself produces under our temproot
    is removable — ``pytest-of-<user>`` directories that no longer contain
    numbered residue, and the ``pytest-current`` symlink. A numbered
    directory anywhere (retained debug evidence of a failing or
    interrupted session), any unrecognized entry at any inspected level,
    or any inspection error keeps the wrapper untouched. Returns ``True``
    only when removal succeeded and an independent ``lexists`` readback
    confirms absence.
    """
    global _session_temproot, _session_temproot_identity
    global _session_temproot_generated_override
    wrapper = _session_temproot
    identity = _session_temproot_identity
    if wrapper is None or identity is None:
        return False
    try:
        current = os.lstat(wrapper)
        if not stat.S_ISDIR(current.st_mode):
            return False  # substituted by a symlink: never follow
        if (current.st_dev, current.st_ino) != identity:
            return False  # substituted by a recreated directory
        with os.scandir(wrapper) as top:
            for entry in top:
                if entry.name == "pytest-current" and entry.is_symlink(follow_symlinks=False):
                    continue
                if entry.is_dir(follow_symlinks=False) and _PYTEST_OF_RE.fullmatch(entry.name):
                    with os.scandir(entry.path) as inner:
                        for sub in inner:
                            if sub.is_dir(follow_symlinks=False) and _NUMBERED_RE.fullmatch(
                                sub.name
                            ):
                                return False  # retained debug residue
                            return False  # unrecognized inside pytest-of-*
                    continue
                return False  # unknown-owned entry: refuse, mutate nothing
        # Re-verify identity immediately before mutation.
        current = os.lstat(wrapper)
        if not stat.S_ISDIR(current.st_mode) or (current.st_dev, current.st_ino) != identity:
            return False
        shutil.rmtree(wrapper)
    except OSError as error:
        print(
            f"mikrus-mcp session temproot cleanup failed for {wrapper}: {error!r}; "
            "the owned wrapper is retained for recovery per docs/ci-troubleshooting.md",
            file=sys.stderr,
        )
        return False
    _session_temproot = None
    _session_temproot_identity = None
    if _session_temproot_generated_override:
        # Only the override this session generated is removed; an
        # operator-provided value was never touched.
        os.environ.pop("PYTEST_DEBUG_TEMPROOT", None)
        _session_temproot_generated_override = False
    return not os.path.lexists(wrapper)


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
    if getattr(config.option, "basetemp", None):
        # An operator-chosen explicit destination bypasses the temproot
        # entirely; no owned wrapper is needed (and none is created —
        # creating one on an unrelated filesystem would be a side effect).
        return
    # Admission passed: establish the owned temporary boundary before any
    # fixture can materialize pytest's shared per-user root. Failure to
    # establish it must refuse the run rather than continue unisolated.
    try:
        wrapper = install_session_temproot()
    except OSError as error:
        pytest.exit(
            "ENVIRONMENT-ADMISSION: cannot establish the owned session "
            f"temporary root ({error}); refusing to run without the "
            "isolation boundary. This is an environment precondition "
            "failure, not a product test failure.",
            returncode=4,
        )
    if wrapper is None:
        # An override was already present and is respected untouched.
        return


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    # trylast: runs after the tmpdir plugin's sessionfinish, which (on a
    # green session) already removed the numbered basetemp. The wrapper is
    # then free of retained residue and provably ours (identity-checked),
    # so it is removed; retained debug residue of a failing/interrupted
    # session keeps it. Release failures emit a diagnostic instead of
    # discarding the ownership state silently.
    release_session_temproot()
