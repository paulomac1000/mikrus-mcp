from __future__ import annotations

import os
import re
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
        # Non-following single-observation identity capture with type
        # check: a substitution between mkdir and this observation is
        # detected instead of adopted.
        observed = os.lstat(candidate)
        if not stat.S_ISDIR(observed.st_mode):
            raise OSError(f"substituted after creation: {candidate} is not a directory")
        identity = (observed.st_dev, observed.st_ino)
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
    cleanup, using directory-descriptor-anchored operations.

    Identity: the wrapper's directory entry (``lstat`` — symlinks are
    never followed) must still be the directory recorded at creation
    (same device and inode). The wrapper is then opened with
    ``O_NOFOLLOW | O_DIRECTORY`` and the descriptor is verified via
    ``fstat`` against the same identity; every subsequent operation is
    anchored to that descriptor, so substituted intermediate directories
    or pathname races cannot redirect the removal.

    Contents: a narrow structural scan — the wrapper may contain only
    ``pytest-of-<user>`` directories holding the ``pytest-current``
    symlink or nothing, and the ``pytest-current`` symlink at the top
    level. A numbered directory anywhere (retained debug evidence of a
    failing or interrupted session), any unrecognized entry, or any
    inspection error retains the wrapper untouched. Removal re-verifies
    each entry via ``lstat(name, dir_fd=...)`` immediately before its own
    ``unlink``/``rmdir`` (both dir_fd-anchored), so a leaf replaced after
    the scan fails closed instead of being consumed. There is no
    recursive deletion. POSIX offers no atomic compare-and-delete against
    arbitrary same-UID mutation: the residual window between an entry's
    verification and its removal is inherent to this model, is
    documented in docs/ci-troubleshooting.md, and any failure retains
    the wrapper for the operator-facing recovery procedure. Session
    ownership state and the exact generated override entry are reset
    after the decision either way, so a retained wrapper never attaches
    the next in-process session. Returns ``True`` only when removal
    succeeded and an independent ``lexists`` readback — guarded to
    distinguish confirmed absence from inspection errors — confirms it.
    """
    global _session_temproot, _session_temproot_identity
    global _session_temproot_generated_override
    wrapper = _session_temproot
    identity = _session_temproot_identity

    def _detach_generated_override() -> None:
        if _session_temproot_generated_override and os.environ.get("PYTEST_DEBUG_TEMPROOT") == str(
            wrapper
        ):
            os.environ.pop("PYTEST_DEBUG_TEMPROOT", None)

    def _retain(reason: str) -> bool:
        # Detach this session from the wrapper regardless of retention, so
        # the next session always establishes its own fresh boundary. The
        # exact generated override value is popped only while the current
        # environment still carries it; an operator replacement of the
        # variable is preserved.
        global _session_temproot, _session_temproot_identity
        global _session_temproot_generated_override
        _session_temproot = None
        _session_temproot_identity = None
        if _session_temproot_generated_override:
            if os.environ.get("PYTEST_DEBUG_TEMPROOT") == str(wrapper):
                os.environ.pop("PYTEST_DEBUG_TEMPROOT", None)
            _session_temproot_generated_override = False
        print(
            f"mikrus-mcp session temproot retained (not removed): {reason}; "
            "recovery per docs/ci-troubleshooting.md",
            file=sys.stderr,
        )
        return False

    if wrapper is None or identity is None:
        return False
    try:
        current = os.lstat(wrapper)
        if not stat.S_ISDIR(current.st_mode):
            return _retain(f"substituted by non-directory at {wrapper}")
        if (current.st_dev, current.st_ino) != identity:
            return _retain(f"identity mismatch at {wrapper} (recreated after creation)")
        # Anchor all mutations to a descriptor bound to the verified
        # inode: O_NOFOLLOW refuses symlink substitution, O_DIRECTORY
        # refuses non-directory replacement, and the fstat comparison
        # refuses a renamed-in foreign directory.
        wrapper_fd = os.open(wrapper, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as error:
        return _retain(f"identity/open failed: {error!r}")
    try:
        fd_stat = os.fstat(wrapper_fd)
        if (fd_stat.st_dev, fd_stat.st_ino) != identity:
            return _retain(f"descriptor identity mismatch at {wrapper}")

        symlinks: list[tuple[str, int]] = []  # (name, dir_fd), unlinked in place
        empty_dirs: list[tuple[str, int, int, int]] = []  # name, wrapper_fd, dev, ino
        with os.scandir(wrapper_fd) as top:
            for entry in top:
                if entry.name == "pytest-current" and entry.is_symlink():
                    symlinks.append((entry.name, wrapper_fd))
                    continue
                if entry.is_dir(follow_symlinks=False) and _PYTEST_OF_RE.fullmatch(entry.name):
                    inner_fd = os.open(
                        entry.name,
                        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                        dir_fd=wrapper_fd,
                    )
                    try:
                        inner_stat = os.fstat(inner_fd)
                        entry_stat = entry.stat(follow_symlinks=False)
                        if (inner_stat.st_dev, inner_stat.st_ino) != (
                            entry_stat.st_dev,
                            entry_stat.st_ino,
                        ):
                            return _retain(f"intermediate replaced: {entry.path}")
                        intermediate_identity = (
                            inner_stat.st_dev,
                            inner_stat.st_ino,
                        )
                        with os.scandir(inner_fd) as inner:
                            for sub in inner:
                                if sub.name == "pytest-current" and sub.is_symlink():
                                    # Verified and removed in place while the
                                    # anchor descriptor is open.
                                    sub_stat = os.lstat(sub.name, dir_fd=inner_fd)
                                    if not stat.S_ISLNK(sub_stat.st_mode):
                                        return _retain(
                                            f"recognized symlink replaced by a regular "
                                            f"entry: {sub.path}"
                                        )
                                    os.unlink(sub.name, dir_fd=inner_fd)
                                    continue
                                if sub.is_dir(follow_symlinks=False) and _NUMBERED_RE.fullmatch(
                                    sub.name
                                ):
                                    return _retain(
                                        "retained numbered debug residue of a failing "
                                        "or interrupted session"
                                    )
                                return _retain(f"unrecognized entry {sub.path}")
                        # The intermediate is now empty of pytest residue; its
                        # removal happens through the wrapper descriptor.
                        empty_dirs.append((entry.name, wrapper_fd) + intermediate_identity)
                    finally:
                        os.close(inner_fd)
                    continue
                return _retain(f"unrecognized entry {entry.path}")
    except OSError as error:
        return _retain(f"inspection failed: {error!r}")

    # Per-entry re-verification (via dir_fd lstat) immediately before each
    # mutation; dir_fd anchoring prevents intermediate-symlink traversal.
    try:
        base_fd = os.open(Path(tempfile.gettempdir()), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            for name, _fd, dev, ino in empty_dirs:
                current_stat = os.lstat(name, dir_fd=wrapper_fd)
                if (current_stat.st_dev, current_stat.st_ino) != (dev, ino):
                    return _retain(f"intermediate substituted before removal: {name}")
                os.rmdir(name, dir_fd=wrapper_fd)
            # Re-verify the wrapper inode through its own descriptor one
            # final time before the last rmdir.
            final_stat = os.lstat(wrapper)
            if (
                not stat.S_ISDIR(final_stat.st_mode)
                or (
                    final_stat.st_dev,
                    final_stat.st_ino,
                )
                != identity
            ):
                return _retain(f"wrapper substituted before final removal: {wrapper}")
            os.rmdir(wrapper, dir_fd=base_fd)
        finally:
            os.close(base_fd)
    except OSError as error:
        return _retain(f"removal failed: {error!r}")

    try:
        os.lstat(wrapper)
    except FileNotFoundError:
        # Confirmed absence (a dangling symlink would still lstat).
        pass
    except OSError as error:
        return _retain(f"readback failed: {error!r}")
    else:
        return _retain("readback failed: path still present after removal")
    _session_temproot = None
    _session_temproot_identity = None
    if _session_temproot_generated_override:
        if os.environ.get("PYTEST_DEBUG_TEMPROOT") == str(wrapper):
            os.environ.pop("PYTEST_DEBUG_TEMPROOT", None)
        _session_temproot_generated_override = False
    return True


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
