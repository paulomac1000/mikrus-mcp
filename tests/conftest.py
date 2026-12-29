from __future__ import annotations

import json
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

# Issue #56 supervisor round: the inode floor observes ONE session's
# headroom; it does not bound how many retained wrappers may accumulate on
# filesystems that never report an inode limit (``f_files == 0``, e.g.
# btrfs dynamic allocation). MAX_SESSION_WRAPPERS is the enforceable
# retained-evidence budget: aligned with pytest's own default retention
# count (3 numbered residue directories) plus the active session. Each
# failing/interrupted session keeps exactly one wrapper as bounded
# retained evidence; later green sessions never prune it, so accumulation
# is exactly countable and admission refuses (exit 4) once the budget is
# exhausted — naming the pattern for exact-identity operator reclamation.
# The budget counts ALL owned wrappers (retained evidence AND active
# sessions) in the same-UID ownership boundary, enforced create-then-
# check at admission: each session's wrapper exists (exclusive mkdir)
# before the authoritative count, so racing sessions cannot both commit
# past it — an over-budget session releases its own just-created wrapper
# and refuses. The bound covers sessions running this conftest revision;
# interruption between creation and rollback leaves owned-format residue
# with a creation receipt (recoverable per runbook), and older revisions
# or foreign writers are outside what admission can enforce.
MAX_SESSION_WRAPPERS = 4

# Creation-clock injection point: tests may replace this with a controlled
# sequence to prove collision retries RE-MEASURE the creation instant
# instead of arithmetically incrementing a stale token.


def _creation_clock() -> int:
    return int(time.time() * 1000)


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

# F18: resource-local creation-custody receipt, written inside every owned
# wrapper at creation (before the admitted test body). The release scan
# recognizes exactly this regular file at the wrapper's top level; owner
# recovery reads it to bind the wrapper to its exact (dev, ino) identity.
CREATION_RECEIPT_NAME = "creation-receipt.json"

# pytest-owned structures inside our wrapper: the per-user intermediate
# ``pytest-of-<user>`` directory and numbered ``pytest-<digits>`` residue.
_PYTEST_OF_RE = re.compile(r"pytest-of-.+")
_NUMBERED_RE = re.compile(r"pytest-\d+")

_session_receipt_identity: tuple[int, int] | None = None
_session_temproot: Path | None = None
_session_temproot_identity: tuple[int, int] | None = None
_session_temproot_generated_override = False
_session_temproot_parent: Path | None = None
_session_original_temproot: str | None = None


class WrapperBudgetExhausted(Exception):
    """Raised when the retention budget is exhausted at admission.

    ``retained_path``/``retained_dev``/``retained_ino`` identify the
    session's own just-created wrapper when it could NOT be safely
    self-released — the resource is retained and its identity is part of
    the refusal message, so the disposition is never silent.
    """

    def __init__(
        self,
        message: str,
        retained_path: str | None = None,
        retained_dev: int | None = None,
        retained_ino: int | None = None,
        ownership: str = "owned",
    ) -> None:
        super().__init__(message)
        self.retained_path = retained_path
        self.retained_dev = retained_dev
        self.retained_ino = retained_ino
        # "owned": identity established, the resource is this session's
        # own just-created wrapper. "unknown": identity could not be
        # established. "substitute": the resource at the pathname is NOT
        # this session's wrapper. Reclamation instructions are only
        # appended for "owned" resources.
        self.ownership = ownership


_OWNED_NAME_RE = re.compile(rf"{re.escape(SESSION_TEMPROOT_PREFIX)}\d+-\d+")


def _detach_session_state(wrapper: Path | None) -> None:
    """Detach this session's ownership state (globals + guarded env
    restore). Used by the retain path and by admission refusals that
    released (or retained) the session's own wrapper — the session no
    longer owns it, so late hooks must not touch that pathname again."""
    global _session_temproot, _session_temproot_identity
    global _session_temproot_generated_override, _session_temproot_parent
    global _session_original_temproot
    if (
        _session_temproot_generated_override
        and wrapper is not None
        and os.environ.get("PYTEST_DEBUG_TEMPROOT") == str(wrapper)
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


def _write_all(fd: int, data: bytes) -> None:
    """Complete write: os.write may write partially (e.g. RLIMIT_FSIZE);
    the custody receipt must never be published truncated."""
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        view = view[written:]


def _count_owned_wrappers(
    root: Path,
    *,
    listdir_fn: Callable[[str], list[str]] = os.listdir,
    stat_fn: Callable[[Path], os.stat_result] = os.lstat,
    euid_fn: Callable[[], int] = os.geteuid,
) -> int:
    """Count owned-format wrapper directories under ``root`` that belong
    to the current UID (AF-1: the budget governs the ownership boundary
    this conftest can actually reclaim — foreign-UID or malformed-name
    entries neither consume the allowance nor are ever adopted or
    deleted). ``lstat`` is used so directory symlinks never count; list
    errors propagate (callers refuse fail-closed)."""
    names = listdir_fn(str(root))
    euid = euid_fn()
    count = 0
    for name in names:
        if not _OWNED_NAME_RE.fullmatch(name):
            continue
        candidate = root / name
        try:
            observed = stat_fn(candidate)
        except FileNotFoundError:
            continue  # genuinely disappeared: not budget-relevant
        except OSError:
            # Unobservable matching entry: counted CONSERVATIVELY — an
            # unresolved observation failure never infers available
            # budget capacity (accounting classification is not deletion
            # authority).
            count += 1
            continue
        if not stat.S_ISDIR(observed.st_mode):
            continue
        if observed.st_uid != euid:
            continue  # foreign owner: outside this budget's boundary
        count += 1
    return count


def _self_release_new_wrapper(
    candidate: Path,
    parent: Path,
    identity: tuple[int, int],
    created: dict[str, tuple[int, int]],
) -> tuple[bool, str]:
    """F20: remove the JUST-CREATED wrapper after a failed admission
    decision. Every mutation is bound to a verified descriptor: the
    wrapper fd is opened once (O_NOFOLLOW), its fstat must match the
    recorded identity, and ONLY artifacts this session actually created
    (``created`` — name → (device, inode) captured at creation, actual
    creation custody, never a basename allowlist) are unlinked, and only
    while the current entry still holds THAT identity (a same-UID actor
    can replace an artifact after creation; the replacement is foreign
    content). Any other or substituted content RETAINS the wrapper with
    nothing deleted. The
    directory is rmdir'd through the canonical parent descriptor only
    when its entire content was this session's own, and a positive
    absence readback confirms removal. Any swapped-in substitute,
    uncreated content, or failure RETAINS the resource. Returns
    ``(released, restoration_outcome)`` — the outcome string
    distinguishes: "custody receipt restored and verified", "custody
    receipt RESTORATION FAILED (err)", and "custody receipt absent
    (never published)" so callers report truthful dispositions."""
    parent_fd: int | None = None
    candidate_fd: int | None = None
    # F22 residual: initialized so the outer OSError handler can never
    # raise UnboundLocalError when a failure precedes every restoration
    # attempt — the value truthfully states that nothing was restored.
    restoration_outcome = "self-release failed before any restoration attempt; wrapper retained"
    try:
        parent_fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        # Re-verify the wrapper binding at its recorded pathname.
        bound = os.lstat(candidate.name, dir_fd=parent_fd)
        if (bound.st_dev, bound.st_ino) != identity:
            return False, "wrapper binding changed before removal (not this session's wrapper)"
        candidate_fd = os.open(candidate, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        fst = os.fstat(candidate_fd)
        if (fst.st_dev, fst.st_ino) != identity:
            return False, (
                "wrapper descriptor identity changed before removal (not this session's wrapper)"
            )
        with os.scandir(candidate_fd) as entries:
            content = {entry.name for entry in entries}
        # F26 (Codex 5077484588): deletion authority is bound to ACTUAL
        # creation and to the CREATION-TIME identity — never to a
        # basename allowlist. A same-UID actor can create a file inside
        # the fresh wrapper before this session's exclusive open, or
        # replace an artifact after creation; in both cases the entry at
        # the created name is foreign content that must survive the
        # rollback untouched.
        uncreated = content - created.keys()
        if uncreated:
            return False, (
                "content this session did not create is present in the "
                f"just-created wrapper ({sorted(uncreated)!r}): nothing "
                "was deleted; the wrapper is retained with that content "
                "untouched (ownership unknown)"
            )
        # Read the custody receipt BEFORE removing anything: if the final
        # rmdir fails, the evidence is restored (F20/CodeRabbit 7520).
        # The entry type is checked with lstat BEFORE opening so a FIFO
        # (or any non-regular entry) cannot block the open; O_NONBLOCK is
        # applied defensively as well.
        receipt_data: bytes | None = None
        if CREATION_RECEIPT_NAME in content:
            receipt_stat = os.lstat(CREATION_RECEIPT_NAME, dir_fd=candidate_fd)
            if not stat.S_ISREG(receipt_stat.st_mode):
                return False, "creation receipt is not a regular file: retain"
            receipt_fd = os.open(
                CREATION_RECEIPT_NAME,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                dir_fd=candidate_fd,
            )
            try:
                receipt_data = os.read(receipt_fd, 65536)
            finally:
                os.close(receipt_fd)
        for name in content:
            entry_stat = os.lstat(name, dir_fd=candidate_fd)
            if not stat.S_ISREG(entry_stat.st_mode):
                return False, "wrapper content is not regular: retain"
            recorded_identity = created.get(name)
            if (
                recorded_identity is not None
                and (
                    entry_stat.st_dev,
                    entry_stat.st_ino,
                )
                != recorded_identity
            ):
                return False, (
                    f"{name!r} was substituted after this session created "
                    "it (creation identity device "
                    f"{recorded_identity[0]}, inode {recorded_identity[1]}; "
                    f"now device {entry_stat.st_dev}, inode "
                    f"{entry_stat.st_ino}): nothing was deleted; the "
                    "wrapper is retained with the substitute untouched"
                )

        # F22: the restoration helper RETURNS the truthful outcome; every
        # return path propagates exactly that outcome (the stale initial
        # string is never reported after a restoration attempt).
        def _restore_receipt() -> str:
            if receipt_data is None:
                return "custody receipt absent (never published)"
            restored_fd: int | None = None
            created_here = False
            owned_identity: tuple[int, int] | None = None
            try:
                restored_fd = os.open(
                    CREATION_RECEIPT_NAME,
                    os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
                    0o600,
                    dir_fd=candidate_fd,
                )
                # From this point the partial receipt file was created by
                # THIS invocation (F26: the create/retain boundary is
                # bound to actual creation, never to the pathname).
                # Capture the exact identity so the SUCCESS path can
                # verify the pathname still holds THIS invocation's
                # restored file before claiming "restored and verified"
                # (a rename-and-replace during restoration must never be
                # reported as verified custody evidence).
                # F26 narrow diagnostic (supervisor): creation is
                # registered BEFORE the descriptor observation — a
                # failed fstat must never downgrade a successful
                # exclusive creation into "no receipt file was created".
                created_here = True
                fd_stat = os.fstat(restored_fd)
                owned_identity = (fd_stat.st_dev, fd_stat.st_ino)
                _write_all(restored_fd, receipt_data)
                verify = os.lstat(CREATION_RECEIPT_NAME, dir_fd=candidate_fd)
                if not stat.S_ISREG(verify.st_mode):
                    raise OSError(2, "restored receipt is not a regular file")
                if owned_identity is not None and (verify.st_dev, verify.st_ino) != owned_identity:
                    raise OSError(2, "restored receipt pathname was replaced during restoration")
                if owned_identity is None:
                    raise OSError(2, "restored receipt identity could not be observed")
                # F26 simplest contract (supervisor): the publication
                # companion is OPTIONAL recovery content — only the
                # canonical receipt is restored; a wrapper with a valid
                # canonical receipt and no companion is recoverable.
                return "custody receipt restored and verified"
            except OSError as restore_error:
                if created_here:
                    # F26 final: failed restoration RETAINS all partial
                    # content — NO cleanup unlink is attempted. An
                    # identity check cannot make a LATER pathname unlink
                    # identity-conditioned (the check-to-mutation window:
                    # a rename-and-replace between the lstat and the
                    # unlink would make the unlink delete the substitute),
                    # and an observation failure must never be reported
                    # as absence (failed observation is UNKNOWN, not
                    # absence). The retained wrapper keeps its partial
                    # receipt content as unverified; recovery happens
                    # only through the documented exact-identity runbook.
                    cleanup = (
                        "the partial receipt content created by this "
                        "restoration attempt is RETAINED at the receipt "
                        "pathname as UNVERIFIED (identity uncertain); it "
                        "was not deleted"
                    )
                elif isinstance(restore_error, FileExistsError):
                    # F26: a file at the receipt pathname already exists
                    # and was NOT created by this invocation — it is
                    # never deleted here.
                    cleanup = (
                        "a file already exists at the receipt pathname "
                        "and was NOT created by this invocation; it was "
                        "left untouched and its ownership is unknown"
                    )
                else:
                    cleanup = (
                        "no receipt file was created by this restoration "
                        "attempt; nothing was deleted"
                    )
                return (
                    "custody receipt RESTORATION FAILED "
                    f"({restore_error!r}) — {cleanup}; the retained "
                    "wrapper has NO usable receipt; treat it as "
                    "unverified"
                )
            finally:
                if restored_fd is not None:
                    os.close(restored_fd)

        def _custody_state() -> str:
            """Truthful custody state after a PRE-REMOVAL failure: the
            canonical receipt was never removed, so it is preserved (or
            restored if somehow already absent)."""
            try:
                os.lstat(CREATION_RECEIPT_NAME, dir_fd=candidate_fd)
            except FileNotFoundError:
                return _restore_receipt()
            except OSError as presence_error:
                return (
                    f"custody receipt presence unknown ({presence_error!r}); retained as unverified"
                )
            return "custody receipt PRESERVED (removal had not removed it)"

        def _restore_removed(removed: list[str]) -> str:
            """Restore removed custody content: the canonical receipt is
            the durable evidence and is restored (identity-verified);
            removed companion names are OPTIONAL and are NOT rebuilt —
            a wrapper with a valid canonical receipt and no companion
            remains fully recoverable (F26 simplest contract)."""
            canonical_removed = CREATION_RECEIPT_NAME in removed
            if canonical_removed:
                return _restore_receipt()
            if removed:
                return (
                    f"removed non-canonical content ({sorted(removed)!r}) "
                    "could not be restored and is retained as unverified; "
                    "the canonical receipt is PRESERVED"
                )
            return "no wrapper content had been removed yet; nothing was restored or deleted"

        # F27 simplest contract: companion content is removed BEFORE the
        # canonical receipt; canonical evidence is removed LAST and is
        # PRESERVED whenever any earlier removal fails — no restoration
        # is needed because nothing durable was lost.
        companion_failure: OSError | None = None
        for name in sorted(n for n in content if n != CREATION_RECEIPT_NAME):
            try:
                os.unlink(name, dir_fd=candidate_fd)
            except OSError as removal_error:
                companion_failure = removal_error
                break
        if companion_failure is not None:
            return False, (
                f"wrapper companion removal failed "
                f"({companion_failure!r}); the canonical custody "
                "receipt is PRESERVED; the wrapper is retained with "
                "its custody evidence intact"
            )
        if CREATION_RECEIPT_NAME in content:
            try:
                os.unlink(CREATION_RECEIPT_NAME, dir_fd=candidate_fd)
            except OSError as removal_error:
                return False, (
                    f"canonical receipt removal failed ({removal_error!r}); "
                    "the canonical receipt is PRESERVED; the wrapper "
                    "is retained"
                )

        # Identity re-check on the descriptor right before removal.
        try:
            fst = os.fstat(candidate_fd)
        except OSError as fst_error:
            # F27 class: companion content may already be removed —
            # restore the canonical evidence and retain truthfully.
            restoration_outcome = _restore_removed(list(content))
            return False, (
                f"wrapper descriptor observation failed ({fst_error!r}); "
                f"{restoration_outcome}; the wrapper is retained"
            )
        if (fst.st_dev, fst.st_ino) != identity:
            restoration_outcome = _custody_state()
            return False, restoration_outcome
        # Re-verify the PATHNAME binding through the canonical parent
        # descriptor: a rename-and-replace swap would otherwise leave the
        # held descriptor pointing at the (moved) original while the
        # rmdir below deleted the foreign replacement. Every failure here
        # restores the custody receipt before returning False.
        try:
            bound = os.lstat(candidate.name, dir_fd=parent_fd)
        except OSError:
            restoration_outcome = _custody_state()
            return False, restoration_outcome
        if (bound.st_dev, bound.st_ino) != identity:
            restoration_outcome = _custody_state()
            return False, restoration_outcome
        try:
            os.rmdir(candidate.name, dir_fd=parent_fd)
        except OSError:
            # The wrapper may have been renamed after the final identity
            # check — removal did NOT succeed, so the wrapper must be
            # reported as retained (never as released). Every removed
            # entry (receipt and tmp hardlink) is restored.
            # F27 simplest contract: every removed companion is gone by
            # design (companion removal precedes canonical removal); the
            # canonical receipt is the durable evidence and is restored
            # WITHOUT rebuilding optional companions.
            restoration_outcome = _restore_receipt()
            return False, restoration_outcome
        try:
            os.lstat(candidate.name, dir_fd=parent_fd)
        except FileNotFoundError:
            return True, (
                "wrapper removed; creation receipt unlinked with it "
                "(positive absence readback verified)"
            )
        # Removal did not complete: restore custody evidence.
        restoration_outcome = _restore_receipt()
        return False, restoration_outcome
    except OSError:
        return False, restoration_outcome
    finally:
        for fd in (candidate_fd, parent_fd):
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass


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
    global _session_receipt_identity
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
    # Pre-check (read-only): refuse BEFORE creating anything when the
    # budget is already exhausted — no admission residue is produced for
    # an attempt that cannot be admitted. The post-create check below
    # remains the race-authoritative decision.
    try:
        pre_count = _count_owned_wrappers(parent)
    except OSError as error:
        raise WrapperBudgetExhausted(
            "ENVIRONMENT-ADMISSION: cannot enumerate session wrappers "
            f"under {parent} ({error}); refusing to start fail-closed "
            "(no wrapper created). This is an environment precondition "
            "failure, not a product test failure."
        ) from error
    # F07 full-budget pre-check: refuse BEFORE creating anything when the
    # budget is already full (>= — an at-budget state admits no further
    # session), so no mkdir or receipt publication happens for an attempt
    # that cannot be admitted. The post-create check below remains the
    # race-authoritative decision for sessions that pass this boundary.
    if pre_count >= MAX_SESSION_WRAPPERS:
        raise WrapperBudgetExhausted(
            f"ENVIRONMENT-ADMISSION: {pre_count} "
            f"{SESSION_TEMPROOT_PREFIX}* session wrappers under {parent} "
            f"have reached the retention budget ({MAX_SESSION_WRAPPERS}); "
            "no wrapper was created. The budget bounds retained evidence "
            "from failing/interrupted sessions plus active sessions. "
            "Release wrappers you own per docs/ci-troubleshooting.md "
            "section 5 (exact-identity verification). This is an "
            "environment precondition failure, not a product test "
            "failure."
        )
    base = parent
    # Millisecond creation token, RE-MEASURED on every collision retry:
    # the token always tracks the actual creation instant and collisions
    # never inflate it (uniqueness comes from time advancing while the
    # 1 ms backoff lets the colliding name drain). The clock is a module
    # global so deterministic tests can inject a controlled sequence and
    # prove the retry re-measures rather than arithmetically incrementing.
    last_error: OSError | None = None
    for _attempt in range(8):
        stamp = _creation_clock()
        candidate = base / f"{SESSION_TEMPROOT_PREFIX}{os.getpid()}-{stamp}"
        try:
            candidate.mkdir(mode=0o700)
        except FileExistsError as error:
            last_error = error
            time.sleep(0.001)
            continue
        try:
            observed = os.lstat(candidate)
        except FileNotFoundError as lstat_error:
            # The wrapper vanished between mkdir and identity capture —
            # nothing to report or retain (nothing this session created
            # exists anymore).
            raise WrapperBudgetExhausted(
                "ENVIRONMENT-ADMISSION: the just-created wrapper "
                f"{candidate} disappeared before identity capture; "
                "nothing was retained. This is an environment "
                "precondition failure, not a product test failure."
            ) from lstat_error
        except OSError as lstat_error:
            # Identity cannot be established: retain the directory
            # WITHOUT deleting it and report it with explicitly unknown
            # identity (F18: no deletion without established custody).
            raise WrapperBudgetExhausted(
                "ENVIRONMENT-ADMISSION: identity of the just-created "
                f"wrapper {candidate} could not be captured "
                f"({lstat_error!r}); the directory is RETAINED with "
                "UNKNOWN identity — do not delete it; recover per "
                "docs/ci-troubleshooting.md §5. This is an environment "
                "precondition failure, not a product test failure.",
                retained_path=str(candidate),
                ownership="unknown",
            ) from lstat_error
        if not stat.S_ISDIR(observed.st_mode):
            raise WrapperBudgetExhausted(
                "ENVIRONMENT-ADMISSION: the just-created wrapper "
                f"{candidate} was substituted by a non-directory before "
                "ownership could be established; the resource is "
                "retained untouched (uncertainty = retain). This is an "
                "environment precondition failure, not a product test "
                "failure.",
                retained_path=str(candidate),
                retained_dev=observed.st_dev,
                retained_ino=observed.st_ino,
                ownership="substitute",
            )
        identity = (observed.st_dev, observed.st_ino)
        # F18 durable creation custody: a resource-local receipt binds the
        # exact pathname and filesystem identity to this creation, is
        # written BEFORE the admitted test body can execute, and survives
        # ordinary failure and SIGKILL — so post-mortem recovery per the
        # runbook can verify custody instead of guessing. Publication is
        # descriptor-anchored (the wrapper fd is identity-verified, the
        # tmp receipt is created O_EXCL|O_NOFOLLOW through it, and the
        # replace is dir_fd-bound), so a pathname swap cannot direct the
        # write outside the wrapper.
        #
        # F18 transaction boundary: the WHOLE post-mkdir establishment
        # (descriptor acquisition, receipt tmp creation, write,
        # publication) is one try/except — no OSError escapes into the
        # generic handler while a just-created wrapper exists. Rollback
        # policy per real state: established identity → identity-bound
        # self-release attempted (released → re-raise as classified
        # environment refusal; not releasable → retained with known
        # identity); identity uncertain/substituted → NOTHING is deleted,
        # the resource is retained and the uncertainty is reported.
        wrapper_fd: int | None = None
        # F26: exactly what THIS session created inside the wrapper,
        # with each artifact's creation-time (device, inode) — the
        # rollback's deletion authority (a basename allowlist would let
        # it consume a same-UID actor's file pre-created in the fresh
        # directory before this session's exclusive open, or a
        # replacement substituted after creation).
        created: dict[str, tuple[int, int]] = {}
        try:
            wrapper_fd = os.open(candidate, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            fd_stat = os.fstat(wrapper_fd)
            if (fd_stat.st_dev, fd_stat.st_ino) != identity:
                # Identity uncertain: the resource at the pathname no
                # longer matches what this session created. Nothing may
                # be deleted here — retain and report BOTH identities,
                # explicitly denying custody of the substitute.
                raise WrapperBudgetExhausted(
                    "ENVIRONMENT-ADMISSION: the resource at "
                    f"{candidate} no longer matches the identity recorded "
                    f"at creation (creation: device {identity[0]}, inode "
                    f"{identity[1]}; now: device {fd_stat.st_dev}, inode "
                    f"{fd_stat.st_ino}). The current resource is NOT this "
                    "session's wrapper — it is retained untouched and "
                    "this session makes no custody claim over it. This "
                    "is an environment precondition failure, not a "
                    "product test failure.",
                    retained_path=str(candidate),
                    ownership="substitute",
                )
            receipt = {
                "name": candidate.name,
                "pid": os.getpid(),
                "token_ms": stamp,
                "dev": observed.st_dev,
                "ino": observed.st_ino,
            }
            receipt_tmp_fd = os.open(
                "creation-receipt.json.tmp",
                os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
                0o600,
                dir_fd=wrapper_fd,
            )
            tmp_stat = os.fstat(receipt_tmp_fd)
            created["creation-receipt.json.tmp"] = (
                tmp_stat.st_dev,
                tmp_stat.st_ino,
            )
            try:
                _write_all(receipt_tmp_fd, json.dumps(receipt).encode())
            finally:
                os.close(receipt_tmp_fd)
            # F26 publication variant (Codex): os.replace silently
            # OVERWRITES whatever a same-UID actor placed at the receipt
            # pathname before publication. Hardlink the tmp into place
            # instead — link is create-if-absent, so a pre-existing
            # foreign receipt fails the publication (FileExistsError)
            # and is later retained untouched by the rollback instead of
            # being consumed. The tmp remains this session's own file.
            os.link(
                "creation-receipt.json.tmp",
                CREATION_RECEIPT_NAME,
                src_dir_fd=wrapper_fd,
                dst_dir_fd=wrapper_fd,
                follow_symlinks=False,
            )
            # F26 publication-cleanup variant (Codex): the tmp is NOT
            # unlinked here. Any pathname unlink after the link has a
            # check-to-mutation window in which a same-UID actor's
            # replacement would be consumed on the SUCCESS path. The tmp
            # remains a second hardlink of THIS session's receipt inode
            # (same dev+ino, recorded below); both release paths
            # recognize it by that identity and unlink it there.
            created[CREATION_RECEIPT_NAME] = created["creation-receipt.json.tmp"]
            # F26 publication variant 5 (Codex): a same-UID actor can
            # replace the tmp between the write and this link — the link
            # would publish the REPLACEMENT as this session's receipt.
            # The published entry must hold the created inode.
            published = os.lstat(CREATION_RECEIPT_NAME, dir_fd=wrapper_fd)
            if (published.st_dev, published.st_ino) != created["creation-receipt.json.tmp"]:
                raise OSError(
                    2,
                    "published receipt does not match the created receipt "
                    "inode (the tmp was substituted after creation)",
                )
        except OSError as establishment_error:
            released, restoration_outcome = _self_release_new_wrapper(
                candidate, parent, identity, created
            )
            if released:
                # Identity-bound rollback succeeded: nothing retained —
                # re-raise as the classified environment refusal.
                raise WrapperBudgetExhausted(
                    "ENVIRONMENT-ADMISSION: could not establish the owned "
                    f"session temporary root at {candidate} "
                    f"({establishment_error!r}); the just-created wrapper "
                    "was rolled back (nothing retained). This is an "
                    "environment precondition failure, not a product test "
                    "failure."
                ) from establishment_error
            raise WrapperBudgetExhausted(
                "ENVIRONMENT-ADMISSION: could not establish the owned "
                f"session temporary root at {candidate} "
                f"({establishment_error!r}); UNRESOLVED DISPOSITION: the "
                "just-created wrapper could not be safely rolled back and "
                "is RETAINED at that pathname "
                f"(device {identity[0]}, inode {identity[1]}); "
                f"{restoration_outcome}; recover it per "
                "docs/ci-troubleshooting.md §5 after verifying that "
                "exact identity. This is an environment precondition "
                "failure, not a product test failure.",
                retained_path=str(candidate),
                retained_dev=identity[0],
                retained_ino=identity[1],
            ) from establishment_error
        finally:
            if wrapper_fd is not None:
                os.close(wrapper_fd)
        _session_temproot = candidate
        _session_temproot_identity = identity
        _session_temproot_parent = parent
        _session_temproot_generated_override = True
        _session_receipt_identity = created[CREATION_RECEIPT_NAME]
        os.environ["PYTEST_DEBUG_TEMPROOT"] = str(candidate)
        # Create-then-check (race-authoritative): the exclusive mkdir
        # committed this session's wrapper, so the count now includes it.
        # Racing sessions cannot both commit past the budget — the one
        # that observes the over-budget state releases its OWN just-
        # created wrapper and refuses. If that self-release cannot
        # complete safely, the wrapper is RETAINED and its identity is
        # reported with the refusal (F20: exit stays classified, the
        # disposition is never silent, and retained evidence is never
        # auto-pruned).
        try:
            post_count = _count_owned_wrappers(parent)
        except OSError as error:
            _detach_session_state(candidate)
            released, enumeration_restoration = _self_release_new_wrapper(
                candidate, parent, identity, created
            )
            if released:
                raise WrapperBudgetExhausted(
                    "ENVIRONMENT-ADMISSION: cannot enumerate session "
                    f"wrappers under {parent} ({error}); refusing to "
                    "start fail-closed (this session's wrapper was "
                    "released). This is an environment precondition "
                    "failure, not a product test failure."
                ) from error
            raise WrapperBudgetExhausted(
                "ENVIRONMENT-ADMISSION: cannot enumerate session "
                f"wrappers under {parent} ({error}); refusing to start "
                f"fail-closed. {enumeration_restoration}.",
                retained_path=str(candidate),
                retained_dev=identity[0],
                retained_ino=identity[1],
            ) from error
        if post_count > MAX_SESSION_WRAPPERS:
            message = (
                f"ENVIRONMENT-ADMISSION: {post_count} "
                f"{SESSION_TEMPROOT_PREFIX}* session wrappers under "
                f"{parent} exceed the retention budget "
                f"({MAX_SESSION_WRAPPERS}); the budget bounds retained "
                "evidence from failing/interrupted sessions plus active "
                "sessions. "
            )
            _detach_session_state(candidate)
            released, self_release_outcome = _self_release_new_wrapper(
                candidate, parent, identity, created
            )
            if released:
                raise WrapperBudgetExhausted(
                    message + "This session's just-created wrapper was released. "
                    "Release wrappers you own per "
                    "docs/ci-troubleshooting.md section 5 (exact-identity "
                    "verification). This is an environment precondition "
                    "failure, not a product test failure."
                )
            raise WrapperBudgetExhausted(
                message + "UNRESOLVED DISPOSITION: this session could not safely "
                "remove its own just-created wrapper; it is RETAINED at "
                f"{candidate} (device {identity[0]}, inode {identity[1]}); "
                f"{self_release_outcome}; recover it per "
                "docs/ci-troubleshooting.md §5 after verifying that exact "
                "identity. This is an environment precondition failure, "
                "not a product test failure.",
                retained_path=str(candidate),
                retained_dev=identity[0],
                retained_ino=identity[1],
            )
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
    global _session_receipt_identity
    wrapper = _session_temproot
    identity = _session_temproot_identity
    parent = _session_temproot_parent

    def _retain(reason: str) -> bool:
        global _session_temproot, _session_temproot_identity
        global _session_temproot_generated_override, _session_temproot_parent
        global _session_original_temproot
        global _session_receipt_identity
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
        _session_receipt_identity = None
        print(
            f"mikrus-mcp session temproot retained (not removed): {reason}; "
            f"wrapper path: {wrapper}; device: {identity[0]}; inode: {identity[1]}; "
            "recovery per docs/ci-troubleshooting.md §5 (verify this exact "
            "identity before any reclamation)",
            file=sys.stderr,
        )
        return False

    def _restore_receipts() -> str:
        """Restore removed custody entries. The canonical receipt is
        recreated and identity-verified once; any other removed name
        (the publication tmp) is recreated as a NO-CLOBBER hardlink of
        the verified canonical receipt so the restored (device, inode)
        pairing satisfies the runbook recovery checks. A rename-and-
        replace during the write, a substituted companion, or any
        failure is reported truthfully (never as verified custody
        evidence)."""
        canonical = next(
            (r for r in receipt_unlinks if r[0] == CREATION_RECEIPT_NAME),
            None,
        )
        if canonical is None:
            return "custody receipt absent (never removed); nothing was restored or deleted"
        name, wfd, _dev, _ino, data = canonical
        try:
            restored_fd = os.open(
                name,
                os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
                0o600,
                dir_fd=wfd,
            )
            try:
                _write_all(restored_fd, data)
                fd_stat = os.fstat(restored_fd)
                verified = os.lstat(name, dir_fd=wfd)
                if not stat.S_ISREG(verified.st_mode):
                    raise OSError(2, "restored receipt is not a regular file")
                if (verified.st_dev, verified.st_ino) != (
                    fd_stat.st_dev,
                    fd_stat.st_ino,
                ):
                    raise OSError(
                        2,
                        "restored receipt pathname was replaced during restoration",
                    )
            finally:
                os.close(restored_fd)
        except OSError as restore_error:
            return f"custody receipt RESTORATION FAILED ({restore_error!r})"
        # F26 simplest contract: removed companions are OPTIONAL and are
        # NOT rebuilt — a wrapper with a valid canonical receipt and no
        # companion remains fully recoverable.
        return "custody receipt restored and verified"

    if wrapper is None or identity is None or parent is None:
        # F19-consistent observability: a missing ownership state at
        # session finish is never silent — a retained outer wrapper
        # would otherwise be undiscoverable.
        print(
            "mikrus-mcp session temproot release skipped: no owned "
            "session state was registered in this process at session "
            "finish (ownership state was consumed or never established)",
            file=sys.stderr,
        )
        return False

    open_fds: list[int] = []
    # Own creation-custody receipt: (name, wrapper_fd, dev, ino, data).
    receipt_unlinks: list[tuple[str, int, int, int, bytes]] = []
    # Publication tmp hardlinks seen during the scan: resolved against
    # the receipt's recorded identity after the scan (same dev+ino =
    # this session's own publication artifact; anything else stays
    # unrecognized and retains the wrapper).
    tmp_candidates: list[tuple[str, int, int, int]] = []
    # Wrapper-level symlinks: (name, container_fd, link_dev, link_ino).
    top_symlinks: list[tuple[str, int, int, int]] = []
    # Intermediate-level symlinks additionally carry their intermediate's
    # basename and identity so the binding is re-verified in Phase 2
    # before anything inside that intermediate is mutated.
    inner_symlinks: list[tuple[str, int, int, int, str, int, int]] = []
    # Empty intermediates: (basename, wrapper_fd, intermediate_dev,
    # intermediate_ino) — the identity is re-verified immediately before
    # the rmdir so a pathname swap between scan and mutation can never
    # make the release consume a foreign replacement directory.
    empty_intermediates: list[tuple[str, int, int, int]] = []
    mutation_error: str | None = None
    parent_fd: int | None = None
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
                # Canonical parent descriptor: anchors the wrapper-binding
                # re-verification and the final basename rmdir.
                parent_fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                open_fds.append(parent_fd)
                with os.scandir(wrapper_fd) as top:
                    for entry in top:
                        if entry.name == CREATION_RECEIPT_NAME and entry.is_file(
                            follow_symlinks=False
                        ):
                            receipt_stat = entry.stat(follow_symlinks=False)
                            if not stat.S_ISREG(receipt_stat.st_mode):
                                mutation_error = (
                                    f"creation receipt is not a regular file: {entry.name}"
                                )
                                break
                            if (
                                _session_receipt_identity is not None
                                and (
                                    receipt_stat.st_dev,
                                    receipt_stat.st_ino,
                                )
                                != _session_receipt_identity
                            ):
                                # F26 variant 5: the receipt was replaced
                                # after this session published it — the
                                # current file is foreign content.
                                mutation_error = (
                                    "creation receipt substituted after "
                                    "publication (creation inode device "
                                    f"{_session_receipt_identity[0]}, inode "
                                    f"{_session_receipt_identity[1]}; now "
                                    f"device {receipt_stat.st_dev}, inode "
                                    f"{receipt_stat.st_ino})"
                                )
                                break
                            receipt_fd = os.open(
                                entry.name,
                                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                                dir_fd=wrapper_fd,
                            )
                            try:
                                opened_stat = os.fstat(receipt_fd)
                                if not stat.S_ISREG(opened_stat.st_mode):
                                    mutation_error = (
                                        f"creation receipt is not a regular file: {entry.name}"
                                    )
                                    break
                                receipt_data = os.read(receipt_fd, 65536)
                            finally:
                                os.close(receipt_fd)
                            receipt_unlinks.append(
                                (
                                    entry.name,
                                    wrapper_fd,
                                    receipt_stat.st_dev,
                                    receipt_stat.st_ino,
                                    receipt_data,
                                )
                            )
                            continue  # own creation custody evidence
                        if entry.name == "creation-receipt.json.tmp" and entry.is_file(
                            follow_symlinks=False
                        ):
                            tmp_stat = entry.stat(follow_symlinks=False)
                            tmp_candidates.append(
                                (entry.name, wrapper_fd, tmp_stat.st_dev, tmp_stat.st_ino)
                            )
                            continue  # resolved against the receipt below
                        if entry.name == "pytest-current" and entry.is_symlink():
                            top_stat = os.lstat(entry.name, dir_fd=wrapper_fd)
                            top_symlinks.append(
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
                                    inner_symlinks.append(
                                        (
                                            sub.name,
                                            inner_fd,
                                            sub_stat.st_dev,
                                            sub_stat.st_ino,
                                            entry.name,
                                            entry_stat.st_dev,
                                            entry_stat.st_ino,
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
                                empty_intermediates.append(
                                    (
                                        entry.name,
                                        wrapper_fd,
                                        entry_stat.st_dev,
                                        entry_stat.st_ino,
                                    )
                                )
                        if mutation_error:
                            break
            # Resolve publication tmp hardlinks: a tmp entry whose
            # (dev, ino) equals the receipt's recorded identity is this
            # session's own publication artifact (same inode hardlinked
            # at publication); it joins the receipt unlinks. Any other
            # tmp content stays unrecognized and retains the wrapper.
            if mutation_error is None:
                for name, wfd, dev, ino in tmp_candidates:
                    matching = [r for r in receipt_unlinks if (r[2], r[3]) == (dev, ino)]
                    if not matching:
                        mutation_error = (
                            "unrecognized entry: publication tmp without "
                            f"a matching receipt inode: {name}"
                        )
                        break
                    receipt_unlinks.append((name, wfd, dev, ino, matching[0][4]))
            # ---- Phase 2: mutations, each re-verified immediately before ----
            if mutation_error is None and parent_fd is not None:
                # Wrapper binding at mutation time, anchored via the
                # canonical parent recorded at creation.
                bind_stat = os.lstat(wrapper.name, dir_fd=parent_fd)
                if (
                    not stat.S_ISDIR(bind_stat.st_mode)
                    or (bind_stat.st_dev, bind_stat.st_ino) != identity
                ):
                    mutation_error = f"wrapper substituted before mutation: {wrapper}"
            if mutation_error is None:
                for name, container_fd, dev, ino in top_symlinks:
                    link_stat = os.lstat(name, dir_fd=container_fd)
                    if not stat.S_ISLNK(link_stat.st_mode):
                        mutation_error = f"recognized symlink replaced by a regular entry: {name}"
                        break
                    if (link_stat.st_dev, link_stat.st_ino) != (dev, ino):
                        mutation_error = f"symlink substituted before removal: {name}"
                        break
                    os.unlink(name, dir_fd=container_fd)
            if mutation_error is None:
                for (
                    name,
                    container_fd,
                    dev,
                    ino,
                    inter_name,
                    inter_dev,
                    inter_ino,
                ) in inner_symlinks:
                    # Intermediate containment: the scanned intermediate
                    # must still be bound at the wrapper's pathname, with
                    # its recorded identity, before anything inside it is
                    # mutated through the held descriptor.
                    bind_stat = os.lstat(inter_name, dir_fd=wrapper_fd)
                    if not stat.S_ISDIR(bind_stat.st_mode) or (
                        bind_stat.st_dev,
                        bind_stat.st_ino,
                    ) != (inter_dev, inter_ino):
                        mutation_error = (
                            f"intermediate binding changed before mutation: {inter_name}"
                        )
                        break
                    link_stat = os.lstat(name, dir_fd=container_fd)
                    if not stat.S_ISLNK(link_stat.st_mode):
                        mutation_error = f"recognized symlink replaced by a regular entry: {name}"
                        break
                    if (link_stat.st_dev, link_stat.st_ino) != (dev, ino):
                        mutation_error = f"symlink substituted before removal: {name}"
                        break
                    os.unlink(name, dir_fd=container_fd)
            if mutation_error is None:
                for name, wfd, dev, ino in empty_intermediates:
                    current_stat = os.lstat(name, dir_fd=wfd)
                    if not stat.S_ISDIR(current_stat.st_mode):
                        mutation_error = f"intermediate substituted before removal: {name}"
                        break
                    if (current_stat.st_dev, current_stat.st_ino) != (dev, ino):
                        mutation_error = f"intermediate identity changed before removal: {name}"
                        break
                    os.rmdir(name, dir_fd=wfd)
            if mutation_error is None and parent_fd is not None:
                # Final wrapper removal: anchored via the canonical parent
                # recorded at creation, using the wrapper's BASENAME.
                final_stat = os.lstat(wrapper.name, dir_fd=parent_fd)
                if (
                    not stat.S_ISDIR(final_stat.st_mode)
                    or (final_stat.st_dev, final_stat.st_ino) != identity
                ):
                    mutation_error = f"wrapper substituted before final removal: {wrapper}"
                else:
                    # Custody evidence is unlinked LAST, immediately
                    # before the wrapper rmdir (F20/CodeRabbit: if removal
                    # fails afterwards, the retained wrapper must keep its
                    # durable identity record).
                    # F27 simplest contract: companion content (the
                    # publication tmp hardlink) is removed BEFORE the
                    # canonical receipt; canonical evidence is removed
                    # LAST and PRESERVED if any removal fails.
                    ordered = [r for r in receipt_unlinks if r[0] != CREATION_RECEIPT_NAME] + [
                        r for r in receipt_unlinks if r[0] == CREATION_RECEIPT_NAME
                    ]
                    for name, wfd, dev, ino, _data in ordered:
                        receipt_stat = os.lstat(name, dir_fd=wfd)
                        if not stat.S_ISREG(receipt_stat.st_mode):
                            mutation_error = f"creation receipt replaced: {name}"
                            break
                        if (receipt_stat.st_dev, receipt_stat.st_ino) != (
                            dev,
                            ino,
                        ):
                            mutation_error = f"creation receipt substituted: {name}"
                            break
                        try:
                            os.unlink(name, dir_fd=wfd)
                        except OSError as unlink_error:
                            mutation_error = (
                                f"custody content removal failed at "
                                f"{name!r} ({unlink_error!r}); the "
                                "canonical receipt is PRESERVED"
                                if name == CREATION_RECEIPT_NAME
                                else f"companion removal failed at {name!r} "
                                f"({unlink_error!r}); the canonical "
                                "receipt is PRESERVED"
                            )
                            break
                    if mutation_error is None:
                        # Re-verify the PATHNAME binding through the
                        # canonical parent descriptor after the receipt
                        # unlink: a rename-and-replace swap would
                        # otherwise make this rmdir delete the foreign
                        # replacement while the moved original lost its
                        # custody receipt. On mismatch, restore the
                        # receipt through the held wrapper descriptor
                        # and retain everything.
                        try:
                            bound = os.lstat(wrapper.name, dir_fd=parent_fd)
                        except OSError:
                            bound = None
                        if bound is None or (bound.st_dev, bound.st_ino) != identity:
                            restoration_outcome = _restore_receipts()
                            mutation_error = (
                                "wrapper binding changed after receipt "
                                f"unlink; {restoration_outcome}; both "
                                "directories retained"
                            )
                    if mutation_error is not None:
                        pass
                    else:
                        try:
                            os.rmdir(wrapper.name, dir_fd=parent_fd)
                        except OSError as rmdir_error:
                            # Restore the custody receipt through the
                            # verified wrapper descriptor (truthful
                            # outcome reporting, F20).
                            restoration_outcome = _restore_receipts()
                            mutation_error = (
                                f"wrapper removal failed "
                                f"({rmdir_error!r}); {restoration_outcome}; "
                                "RETAINED at its pathname with the "
                                "recorded identity"
                            )
                if mutation_error is None:
                    try:
                        os.lstat(wrapper.name, dir_fd=parent_fd)
                    except FileNotFoundError:
                        pass
                    else:
                        mutation_error = "wrapper still present after removal (readback failed)"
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
    _session_receipt_identity = None
    if _session_temproot_generated_override:
        # Restore only what this session itself set: an operator who
        # changed PYTEST_DEBUG_TEMPROOT mid-session keeps their new value.
        if os.environ.get("PYTEST_DEBUG_TEMPROOT") == str(wrapper):
            if _session_original_temproot is not None:
                os.environ["PYTEST_DEBUG_TEMPROOT"] = _session_original_temproot
            else:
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
        explicit = getattr(config.option, "basetemp", None)
        if explicit:
            destination = Path(os.path.abspath(str(explicit)))
            if os.path.lexists(destination):
                return (
                    "ENVIRONMENT-ADMISSION: explicit --basetemp destination "
                    f"{destination} already exists and is not repository-owned; "
                    "pytest removes a pre-existing destination at session "
                    "start, so point --basetemp at a fresh path you created. "
                    "Refusing fail-closed to avoid deleting a non-owned "
                    "destination. This is an environment precondition "
                    "failure, not a product test failure."
                )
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
    # The wrapper-budget decision runs AFTER this session's wrapper is
    # atomically created (create-then-check) — see pytest_configure.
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
    except WrapperBudgetExhausted as exhausted:
        # F20: the classified ENVIRONMENT-ADMISSION exit 4 is preserved
        # even when the over-budget self-release failed — a retained
        # wrapper's identity is reported, never silently dropped, and an
        # assertion here can never replace exit 4 with INTERNALERROR.
        detail = str(exhausted)
        if exhausted.retained_path is not None:
            if exhausted.ownership == "owned":
                detail += (
                    " UNRESOLVED DISPOSITION: this session could not safely "
                    "remove its own just-created wrapper; it is RETAINED at "
                    f"{exhausted.retained_path} (device "
                    f"{exhausted.retained_dev}, inode {exhausted.retained_ino}); "
                    "recover it per docs/ci-troubleshooting.md §5 after "
                    "verifying that exact identity."
                )
            elif exhausted.ownership == "unknown":
                detail += (
                    " UNRESOLVED DISPOSITION: a just-created wrapper is "
                    f"RETAINED at {exhausted.retained_path} with UNKNOWN "
                    "identity (identity capture failed) — this session "
                    "makes no custody claim; do NOT delete it; recovery "
                    "requires qualified attribution per "
                    "docs/ci-troubleshooting.md §5."
                )
            else:  # substitute
                detail += (
                    " UNRESOLVED DISPOSITION: the resource at "
                    f"{exhausted.retained_path} is a SUBSTITUTE (identity "
                    "mismatch) — this session makes no custody claim over "
                    "it and did not delete it; recovery requires "
                    "qualified attribution per "
                    "docs/ci-troubleshooting.md §5."
                )
        pytest.exit(detail, returncode=4)
    except OSError as error:
        pytest.exit(
            "ENVIRONMENT-ADMISSION: cannot establish the owned session "
            f"temporary root ({error}); refusing to run without the "
            "isolation boundary. This is an environment precondition "
            "failure, not a product test failure.",
            returncode=4,
        )
    if wrapper is None:
        # install_session_temproot returns None only when this session
        # already owns a wrapper (_session_temproot was set) — i.e. a
        # nested install attempt. Nothing further to establish here.
        return


def pytest_unconfigure(config: pytest.Config) -> None:
    # F19 lifecycle closure: informational invocations (--help, --markers)
    # run pytest_configure without ever starting a session, so
    # pytest_sessionfinish never fires and the owned wrapper would leak.
    # Idempotent: release returns False when nothing is owned, its
    # identity checks make double cleanup unable to touch foreign
    # resources, and the guarded restore protects environment state.
    release_session_temproot()


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    # trylast: runs after the tmpdir plugin's sessionfinish, which (on a
    # green session) already removed the numbered basetemp. The wrapper is
    # then free of retained residue and provably ours (identity-checked),
    # so it is removed; retained debug residue of a failing/interrupted
    # session keeps it. Release failures emit a diagnostic instead of
    # discarding the ownership state silently.
    release_session_temproot()
