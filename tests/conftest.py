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
_session_temproot_parent: Path | None = None
_session_original_temproot: str | None = None


def install_session_temproot() -> Path | None:
    """Create this session's owned temporary root and point pytest's
    ``PYTEST_DEBUG_TEMPROOT`` at it. Establishes the owned boundary inside
    whatever temporary root is in effect (default or override), so no
    execution path silently falls back to the shared per-user root.
    Records the canonical parent and the original override value for
    restoration at release. Ownership is bound to the directory's
    filesystem identity (device + inode) captured at creation.
    """
    global _session_temproot, _session_temproot_identity
    global _session_temproot_generated_override, _session_temproot_parent
    global _session_original_temproot
    if _session_temproot is not None:
        return None
    # Determine the parent: use the override path if present, else default
    override = os.environ.get("PYTEST_DEBUG_TEMPROOT")
    _session_original_temproot = override
    if override:
        parent = Path(override)
        parent.mkdir(parents=True, exist_ok=True)
    else:
        parent = Path(tempfile.gettempdir())
    # Verify parent is a real directory (not a symlink on the critical path)
    parent = parent.resolve()
    if not parent.is_dir():
        raise OSError(f"temporary parent {parent} is not a directory")
    base = parent
    stamp = int(time.time())
    last_error: OSError | None = None
    for attempt in range(8):
        candidate = base / f"{SESSION_TEMPROOT_PREFIX}{os.getpid()}-{stamp + attempt}"
        try:
            candidate.mkdir(mode=0o700)
        except FileExistsError as error:
            last_error = error
            continue
        observed = os.lstat(candidate)
        if not stat.S_ISDIR(observed.st_mode):
            raise OSError(f"substituted after creation: {candidate} is not a directory")
        identity = (observed.st_dev, observed.st_ino)
        _session_temproot = candidate
        _session_temproot_identity = identity
        _session_temproot_parent = parent
        _session_temproot_generated_override = True
        os.environ["PYTEST_DEBUG_TEMPROOT"] = str(candidate)
        return candidate
    raise OSError(
        f"cannot establish owned session temporary root under {base} "
        f"(all candidate names occupied: {last_error})"
    )


def release_session_temproot() -> bool:
    """Remove this session's own wrapper root after pytest's finish-time
    cleanup, anchored to the canonical parent recorded at creation.

    Phase 1 is a strictly non-mutating structural scan. Phase 2 performs
    the collected removals, each re-verified via ``lstat(name, dir_fd=...)``
    immediately before its own ``unlink``/``rmdir``. There is no recursive
    deletion. Any check failure retains the wrapper and detaches session
    state. On success, the original ``PYTEST_DEBUG_TEMPROOT`` value (if
    any) is restored so subsequent in-process sessions inherit the
    operator's intent.
    """
    global _session_temproot, _session_temproot_identity
    global _session_temproot_generated_override, _session_temproot_parent
    global _session_original_temproot
    wrapper = _session_temproot
    identity = _session_temproot_identity
    parent = _session_temproot_parent

    def _retain(reason: str) -> bool:
        global _session_temproot, _session_temproot_identity
        global _session_temproot_generated_override, _session_temproot_parent
        global _session_original_temproot
        if _session_temproot_generated_override and os.environ.get("PYTEST_DEBUG_TEMPROOT") == str(
            wrapper
        ):
            if _session_original_temproot is not None:
                os.environ["PYTEST_DEBUG_TEMPROOT"] = _session_original_temproot
            else:
                os.environ.pop("PYTEST_DEBUG_TEMPROOT", None)
        _session_temproot = None
        _session_temproot_identity = None
        _session_temproot_parent = None
        _session_original_temproot = None
        _session_temproot_generated_override = False
        print(
            f"mikrus-mcp session temproot retained (not removed): {reason}; "
            "recovery per docs/ci-troubleshooting.md",
            file=sys.stderr,
        )
        return False

    if wrapper is None or identity is None or parent is None:
        return False

    open_fds: list[int] = []
    symlinks: list[tuple[str, int, int, int]] = []
    empty_dirs: list[tuple[str, int]] = []
    mutation_error: str | None = None
    try:
        current = os.lstat(wrapper)
        if not stat.S_ISDIR(current.st_mode):
            mutation_error = f"substituted by non-directory at {wrapper}"
        elif (current.st_dev, current.st_ino) != identity:
            mutation_error = f"identity mismatch at {wrapper}"
        else:
            wrapper_fd = os.open(wrapper, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            open_fds.append(wrapper_fd)
            if (os.fstat(wrapper_fd).st_dev, os.fstat(wrapper_fd).st_ino) != identity:
                mutation_error = f"descriptor identity mismatch at {wrapper}"
            else:
                with os.scandir(wrapper_fd) as top:
                    for entry in top:
                        if entry.name == "pytest-current" and entry.is_symlink():
                            top_stat = os.lstat(entry.name, dir_fd=wrapper_fd)
                            symlinks.append(
                                (entry.name, wrapper_fd, top_stat.st_dev, top_stat.st_ino)
                            )
                            continue
                        if not (
                            entry.is_dir(follow_symlinks=False)
                            and _PYTEST_OF_RE.fullmatch(entry.name)
                        ):
                            mutation_error = f"unrecognized entry {entry.path}"
                            break
                        entry_stat = entry.stat(follow_symlinks=False)
                        inner_fd = os.open(
                            entry.name,
                            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                            dir_fd=wrapper_fd,
                        )
                        open_fds.append(inner_fd)
                        inner_stat = os.fstat(inner_fd)
                        if (inner_stat.st_dev, inner_stat.st_ino) != (
                            entry_stat.st_dev,
                            entry_stat.st_ino,
                        ):
                            mutation_error = f"intermediate replaced: {entry.path}"
                            break
                        with os.scandir(inner_fd) as inner:
                            for sub in inner:
                                if sub.name == "pytest-current" and sub.is_symlink():
                                    sub_stat = os.lstat(sub.name, dir_fd=inner_fd)
                                    symlinks.append(
                                        (
                                            sub.name,
                                            inner_fd,
                                            sub_stat.st_dev,
                                            sub_stat.st_ino,
                                        )
                                    )
                                    continue
                                if sub.is_dir(follow_symlinks=False) and _NUMBERED_RE.fullmatch(
                                    sub.name
                                ):
                                    mutation_error = (
                                        "retained numbered debug residue of a "
                                        "failing or interrupted session"
                                    )
                                    break
                                mutation_error = f"unrecognized entry {sub.path}"
                                break
                            else:
                                empty_dirs.append((entry.name, wrapper_fd))
                        if mutation_error:
                            break
            # ---- Phase 2: mutations, each re-verified immediately before ----
            if mutation_error is None:
                for name, parent_fd, dev, ino in symlinks:
                    link_stat = os.lstat(name, dir_fd=parent_fd)
                    if not stat.S_ISLNK(link_stat.st_mode):
                        mutation_error = f"recognized symlink replaced by a regular entry: {name}"
                        break
                    if (link_stat.st_dev, link_stat.st_ino) != (dev, ino):
                        mutation_error = f"symlink substituted before removal: {name}"
                        break
                    os.unlink(name, dir_fd=parent_fd)
            if mutation_error is None:
                for name, wfd in empty_dirs:
                    current_stat = os.lstat(name, dir_fd=wfd)
                    if not stat.S_ISDIR(current_stat.st_mode):
                        mutation_error = f"intermediate substituted before removal: {name}"
                        break
                    os.rmdir(name, dir_fd=wfd)
            if mutation_error is None:
                # Final wrapper removal: anchored via the canonical parent
                # recorded at creation, using the wrapper's BASENAME.
                parent_fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                open_fds.append(parent_fd)
                final_stat = os.lstat(wrapper.name, dir_fd=parent_fd)
                if (
                    not stat.S_ISDIR(final_stat.st_mode)
                    or (final_stat.st_dev, final_stat.st_ino) != identity
                ):
                    mutation_error = f"wrapper substituted before final removal: {wrapper}"
                else:
                    os.rmdir(wrapper.name, dir_fd=parent_fd)
    except OSError as error:
        mutation_error = f"lifecycle failed: {error!r}"
    finally:
        for fd in open_fds:
            try:
                os.close(fd)
            except OSError:
                pass

    if mutation_error is not None:
        return _retain(mutation_error)

    try:
        os.lstat(wrapper)
    except FileNotFoundError:
        pass
    except OSError as error:
        return _retain(f"readback failed: {error!r}")
    else:
        return _retain("readback failed: path still present after removal")
    _session_temproot = None
    _session_temproot_identity = None
    _session_temproot_parent = None
    if _session_temproot_generated_override:
        if _session_original_temproot is not None:
            os.environ["PYTEST_DEBUG_TEMPROOT"] = _session_original_temproot
        elif os.environ.get("PYTEST_DEBUG_TEMPROOT") == str(wrapper):
            os.environ.pop("PYTEST_DEBUG_TEMPROOT", None)
        _session_temproot_generated_override = False
        _session_original_temproot = None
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
            "this filesystem's temporary root (they accumulate across "
            "failing/interrupted sessions), or run on a filesystem "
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
    wrapper = None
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
