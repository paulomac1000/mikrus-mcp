"""Issue #56 regressions: pinned tmp retention policy and inode admission.

The retention pin (``tmp_path_retention_policy = "failed"``) and the
session-start inode admission gate in ``tests/conftest.py`` exist because the
unit suite allocates ~170k filesystem entries per session and the pytest
default retention policy ("all", keep=3, 3-day lock window) multiplied that
into ~500k retained inodes on inode-constrained tmpfs. These tests fail if
either control is silently removed, disconnected from the pytest lifecycle,
or changed to the wrong filesystem/exit-code/threshold semantics.

Lifecycle tests exercise the real ``pytest_configure`` hook inside isolated
subprocess drivers with injected ``statvfs`` observations (the direct-hook
drivers simulate configuration-hook execution; one test drives a complete
``pytest.main`` session end-to-end through the real exit-code path) —
deterministic fault injection; the shared host is never driven to real
ENOSPC.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import MIN_FREE_INODES, inode_admission_failure

REPO_ROOT = Path(__file__).resolve().parents[2]
REPO_TESTS = Path(__file__).resolve().parents[1]

# Field order: f_bsize, f_frsize, f_blocks, f_bfree, f_bavail, f_files,
# f_ffree, f_favail, f_flag, f_namemax (statvfs(3)).
_FIELDS = (4096, 4096, 100, 100, 100, 100, 100, 100, 0, 255)


def _statvfs(*, f_files: int, f_favail: int) -> os.statvfs_result:
    fields = list(_FIELDS)
    fields[5] = f_files
    fields[7] = f_favail
    return os.statvfs_result(tuple(fields))


# --- policy pin -----------------------------------------------------------


def test_retention_policy_is_pinned_to_failed(pytestconfig: pytest.Config) -> None:
    """A green session removes its whole pytest-managed basetemp (best-effort
    cleanup, observed zero residue across consecutive green runs); a failing
    session keeps its numbered directory as debug residue, pruned per the
    retention rules (tmp_path_retention_count default 3, lock-protected).
    The default "all" policy retains every session within a 3-day lock
    window, which multiplied this suite's ~170k-inode session footprint into
    ~500k retained inodes on tmpfs."""
    assert pytestconfig.getini("tmp_path_retention_policy") == "failed"


def test_admission_threshold_is_the_documented_value() -> None:
    """The floor must stay at the documented 262144 (~1.5x one session's
    measured ~170k allocation); silently lowering it would defeat admission."""
    assert MIN_FREE_INODES == 262_144


# --- decision helper (unit level) -----------------------------------------


def test_admission_blocks_below_inode_threshold(tmp_path: Path) -> None:
    """One inode below the floor must refuse with the environment
    classification prefix and actionable wording."""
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


def test_admission_refuses_fail_closed_on_statvfs_error(tmp_path: Path) -> None:
    """An unobservable filesystem must produce a classified refusal naming
    the probe path and the underlying error — never a silent admission."""

    def failing_statvfs(_path: str) -> os.statvfs_result:
        raise OSError(13, "Permission denied")

    refusal = inode_admission_failure(tmp_path, statvfs_fn=failing_statvfs)
    assert refusal is not None
    assert refusal.startswith("ENVIRONMENT-ADMISSION:")
    assert str(tmp_path) in refusal
    assert "Permission denied" in refusal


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


# --- lifecycle integration (isolated subprocess pytest.main sessions) ------

_DRIVER = """
import os, sys
import _pytest.outcomes
from pathlib import Path

class _RecordingFake:
    def __init__(self, exact_paths, default):
        self.exact_paths = dict()
        for p, fields in exact_paths.items():
            self.exact_paths[os.path.abspath(p)] = tuple(fields)
        self.default = tuple(default)
        self.probed = []
    def __call__(self, path):
        self.probed.append(os.path.abspath(path))
        return os.statvfs_result(self.exact_paths.get(os.path.abspath(path), self.default))

sys.path.insert(0, {tests_dir!r})
from conftest import pytest_configure, release_session_temproot  # noqa: E402

fake = _RecordingFake({exact_paths!r}, {default!r})
os.statvfs = fake

import tempfile  # noqa: E402

if {patch_gettempdir}:
    def _broken_gettempdir():
        raise OSError(2, {gettempdir_error!r})
    tempfile.gettempdir = _broken_gettempdir
if {patch_abspath}:
    def _broken_abspath(p):
        raise OSError(13, {abspath_error!r})
    os.path.abspath = _broken_abspath

os.chdir({cwd!r})

import pytest  # noqa: E402

class _NS:
    collectonly = {collectonly!r}
    basetemp = {basetemp!r}

class _Cfg:
    option = _NS()
    rootpath = Path({rootpath!r})

try:
    pytest_configure(_Cfg())
except _pytest.outcomes.Exit as stop:
    print("REFUSED", str(stop))
    print("PROBED", " ".join(fake.probed))
    sys.exit(stop.returncode if isinstance(stop.returncode, int) else 1)
print("ADMITTED")
print("PROBED", " ".join(fake.probed))
# F13 lifecycle: a driver that ran the real configure hook created its
# own wrapper — it must release it (independent readback) or every
# admitted probe leaks one retained wrapper.
if not {collectonly!r} and {basetemp!r} is None:
    print("WRAPPER_RELEASED", release_session_temproot())
"""


def _run_gate_probe(
    *,
    collectonly: bool,
    basetemp: str | None,
    cwd: str,
    exact_paths: dict[str, os.statvfs_result],
    default: os.statvfs_result,
    gettempdir_error: str | None = None,
    abspath_error: str | None = None,
    temproot: str | None = "/tmp",
) -> subprocess.CompletedProcess[str]:
    driver = _DRIVER.format(
        tests_dir=str(REPO_TESTS),
        collectonly=collectonly,
        basetemp=basetemp,
        cwd=cwd,
        rootpath=str(REPO_ROOT),
        exact_paths={p: tuple(f) for p, f in exact_paths.items()},
        default=tuple(default),
        patch_gettempdir=gettempdir_error is not None,
        gettempdir_error=gettempdir_error or "",
        patch_abspath=abspath_error is not None,
        abspath_error=abspath_error or "",
    )
    env = dict(os.environ)
    # Keep the driver's real temporary directory discovery away from the
    # probe filesystems; the injected fakes decide admission. Tests that
    # exercise the discovery path itself unset the override.
    env.pop("PYTEST_DEBUG_TEMPROOT", None)
    if temproot is not None:
        env["PYTEST_DEBUG_TEMPROOT"] = temproot
    return subprocess.run(  # noqa: S603
        [sys.executable, "-c", driver],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
    )


def test_lifecycle_refusal_prevents_admission(tmp_path: Path) -> None:
    """Full lifecycle: the real pytest_configure hook must refuse with exit
    code 4 when the effective filesystem (default temproot) is below the
    floor — the gate is wired into the pytest lifecycle, not a dead helper."""
    low = _statvfs(f_files=1_048_576, f_favail=MIN_FREE_INODES - 1)
    done = _run_gate_probe(
        collectonly=False,
        basetemp=None,
        cwd=str(tmp_path),
        exact_paths={},
        default=low,
    )
    assert done.returncode == 4
    assert "REFUSED ENVIRONMENT-ADMISSION" in done.stdout
    assert "ADMITTED" not in done.stdout


def test_lifecycle_admission_with_headroom(tmp_path: Path) -> None:
    """A healthy filesystem must admit the session (no false refusal).
    The probe temproot is a fresh disposable root: the wrapper budget
    counts only this root's wrappers, so historical accumulation on the
    host's shared temporary root cannot mask the admission semantics
    under test."""
    ample = _statvfs(f_files=1_048_576, f_favail=MIN_FREE_INODES)
    done = _run_gate_probe(
        collectonly=False,
        basetemp=None,
        cwd=str(tmp_path),
        exact_paths={},
        default=ample,
        temproot=str(tmp_path / "probe-root"),
    )
    assert done.returncode == 0
    assert "ADMITTED" in done.stdout
    # F13: the admitted probe driver released its own wrapper.
    assert "WRAPPER_RELEASED True" in done.stdout


def test_lifecycle_collect_only_bypasses_admission(tmp_path: Path) -> None:
    """Collection-only runs must bypass admission even below the floor."""
    low = _statvfs(f_files=1_048_576, f_favail=MIN_FREE_INODES - 1)
    done = _run_gate_probe(
        collectonly=True,
        basetemp=None,
        cwd=str(tmp_path),
        exact_paths={},
        default=low,
    )
    assert done.returncode == 0
    assert "ADMITTED" in done.stdout


def test_lifecycle_explicit_basetemp_takes_precedence(tmp_path: Path) -> None:
    """An explicit --basetemp must be probed exactly where pinned pytest
    resolves it (``os.path.abspath`` — process-CWD-relative) instead of the
    default root. Both counterexamples are checked from a synthetic working
    directory, independent of where this repository is checked out:
    a healthy explicit destination must admit even when the default temproot
    is below the floor (no false refusal), and an exhausted explicit
    destination must refuse even when the default temproot is healthy (no
    false admission)."""
    exhausted = _statvfs(f_files=1_048_576, f_favail=1)
    ample = _statvfs(f_files=1_048_576, f_favail=1_000_000)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    # Existing ancestor the gate must land on for the not-yet-created
    # destination "scratch/relative-tmp".
    destination_probe = str(scratch)

    healthy_destination = _run_gate_probe(
        collectonly=False,
        basetemp="relative-tmp",
        cwd=str(scratch),
        exact_paths={destination_probe: ample, "/tmp": exhausted},
        default=exhausted,
    )
    assert healthy_destination.returncode == 0
    assert "ADMITTED" in healthy_destination.stdout
    assert f"PROBED {destination_probe}" in healthy_destination.stdout

    exhausted_destination = _run_gate_probe(
        collectonly=False,
        basetemp="relative-tmp",
        cwd=str(scratch),
        exact_paths={destination_probe: exhausted, "/tmp": ample},
        default=ample,
    )
    assert exhausted_destination.returncode == 4
    assert "ADMITTED" not in exhausted_destination.stdout
    assert "REFUSED ENVIRONMENT-ADMISSION" in exhausted_destination.stdout
    assert f"PROBED {destination_probe}" in exhausted_destination.stdout


def test_lifecycle_tempdir_discovery_failure_refuses_classified(
    tmp_path: Path,
) -> None:
    """R3-F01: when Python's temporary-directory discovery cannot find a
    usable directory (e.g. inode exhaustion of every candidate), the gate
    must refuse fail-closed with the environment classification and exit 4
    instead of leaking an unclassified FileNotFoundError."""
    done = _run_gate_probe(
        collectonly=False,
        basetemp=None,
        cwd=str(tmp_path),
        exact_paths={},
        default=_statvfs(f_files=1_048_576, f_favail=MIN_FREE_INODES),
        gettempdir_error="No usable temporary directory found",
        temproot=None,
    )
    assert done.returncode == 4
    assert "REFUSED ENVIRONMENT-ADMISSION" in done.stdout
    assert "cannot determine the effective temporary filesystem" in done.stdout
    assert "No usable temporary directory" in done.stdout


def test_lifecycle_explicit_discovery_failure_refuses_classified(
    tmp_path: Path,
) -> None:
    """R3-F01: an unresolvable explicit --basetemp destination (path
    resolution failing with OSError) must also produce the classified
    fail-closed refusal."""
    done = _run_gate_probe(
        collectonly=False,
        basetemp="relative-tmp",
        cwd=str(tmp_path),
        exact_paths={},
        default=_statvfs(f_files=1_048_576, f_favail=MIN_FREE_INODES),
        abspath_error="Permission denied",
    )
    assert done.returncode == 4
    assert "REFUSED ENVIRONMENT-ADMISSION" in done.stdout
    assert "cannot determine the effective temporary filesystem" in done.stdout


def test_lifecycle_end_to_end_real_pytest_session() -> None:
    """Real pytest session through pytest.main with injected low statvfs:
    the conftest hook must fire, no tests may execute, and the process must
    exit 4 with the environment classification."""
    driver = "\n".join(
        [
            "import os, sys",
            f"sys.path.insert(0, {str(REPO_TESTS)!r})",
            f"fields = ({', '.join(str(f) for f in _FIELDS)})",
            "patched = (*fields[:5], 1048576, 100, 262143, 0, 255)",
            "os.statvfs = lambda p: os.statvfs_result(patched)",
            "import pytest",
            "args = ['-q', '--rootdir', "
            f"{str(REPO_ROOT)!r}, '-c', {str(REPO_ROOT / 'pyproject.toml')!r},",
            f"     {str(REPO_TESTS / 'unit' / 'test_config.py')!r}]",
            "try:",
            "    code = pytest.main(args)",
            '    print("MAIN_RETURNED", code)',
            "except SystemExit as stop:",
            '    print("SYSTEM_EXIT", stop.code)',
            "    code = stop.code",
            "sys.exit(code if isinstance(code, int) else 1)",
        ]
    )
    done = subprocess.run(  # noqa: S603
        [sys.executable, "-c", driver],
        capture_output=True,
        text=True,
        timeout=180,
        cwd=str(REPO_ROOT),
    )
    assert done.returncode == 4
    assert "ENVIRONMENT-ADMISSION:" in done.stderr
    assert "passed" not in done.stdout  # no test executed


# --- F07: enforceable wrapper retention budget ------------------------------


def test_retention_budget_constant_is_the_documented_value() -> None:
    """The enforceable retained-evidence budget: pytest's default
    retention count (3) plus the active session. Silently lowering it
    would reclaim evidence too aggressively; raising it would weaken the
    bound on filesystems that never report an inode limit."""
    from conftest import MAX_SESSION_WRAPPERS

    assert MAX_SESSION_WRAPPERS == 4


def test_retention_budget_refuses_at_exhaustion(tmp_path: Path) -> None:
    """At the budget the admission decision refuses with the environment
    classification, naming the wrapper pattern; one below the budget
    passes. The budget counts RETAINED evidence — dead-pid wrappers —
    and is independent of the inode floor."""
    from conftest import (
        MAX_SESSION_WRAPPERS,
        SESSION_TEMPROOT_PREFIX,
        wrapper_retention_budget_failure,
    )

    for index in range(MAX_SESSION_WRAPPERS):
        (tmp_path / f"{SESSION_TEMPROOT_PREFIX}424242-{index}").mkdir()
    message = wrapper_retention_budget_failure(tmp_path, listdir_fn=os.listdir)
    assert message is not None
    assert "ENVIRONMENT-ADMISSION" in message
    assert "retention budget" in message
    shutil.rmtree(tmp_path / f"{SESSION_TEMPROOT_PREFIX}424242-0")
    assert wrapper_retention_budget_failure(tmp_path, listdir_fn=os.listdir) is None


def test_retention_budget_ignores_live_session_wrappers(tmp_path: Path) -> None:
    """Wrappers of live sessions — including this one and any concurrent
    foreign consumer — are active resources, not retained evidence: they
    never consume the budget."""
    import time

    from conftest import (
        MAX_SESSION_WRAPPERS,
        SESSION_TEMPROOT_PREFIX,
        wrapper_retention_budget_failure,
    )

    epoch_ms = int(time.time() * 1000)
    for index in range(MAX_SESSION_WRAPPERS):
        (tmp_path / f"{SESSION_TEMPROOT_PREFIX}{os.getpid()}-{epoch_ms + index}").mkdir()
    assert wrapper_retention_budget_failure(tmp_path, listdir_fn=os.listdir) is None


def test_retention_budget_counts_only_real_directories(tmp_path: Path) -> None:
    """Foreign content, prefix-named plain files, and symlinks are never
    owned wrappers and never consume the budget."""
    from conftest import (
        SESSION_TEMPROOT_PREFIX,
        wrapper_retention_budget_failure,
    )

    (tmp_path / "pytest-of-someone").mkdir()
    (tmp_path / f"{SESSION_TEMPROOT_PREFIX}999-1").write_text("file, not dir")
    target = tmp_path / "elsewhere"
    target.mkdir()
    (tmp_path / f"{SESSION_TEMPROOT_PREFIX}999-2").symlink_to(target)
    assert wrapper_retention_budget_failure(tmp_path, listdir_fn=os.listdir) is None


def test_retention_budget_fails_closed_on_listdir_error(tmp_path: Path) -> None:
    """An unenumerable root refuses fail-closed with the environment
    classification (admission never proceeds on unknown state)."""
    from conftest import wrapper_retention_budget_failure

    def broken(path: str) -> list[str]:
        raise OSError(13, "permission denied")

    message = wrapper_retention_budget_failure(tmp_path, listdir_fn=broken)
    assert message is not None
    assert "ENVIRONMENT-ADMISSION" in message
    assert "cannot enumerate" in message


def test_retention_budget_handles_missing_root(tmp_path: Path) -> None:
    """A not-yet-existing root has zero accumulated wrappers."""
    from conftest import wrapper_retention_budget_failure

    assert (
        wrapper_retention_budget_failure(tmp_path / "does-not-exist", listdir_fn=os.listdir) is None
    )


def test_lifecycle_budget_refusal_prevents_admission(tmp_path: Path) -> None:
    """Full lifecycle: retention-budget exhaustion refuses admission
    (exit 4) even with ample inode headroom — the budget bounds retained
    wrappers independently of inode reporting. The sandbox wrappers are
    created by this test process and reclaimed by exact name."""
    from conftest import MAX_SESSION_WRAPPERS, SESSION_TEMPROOT_PREFIX

    root = tmp_path / "budget-root"
    root.mkdir()
    created = [
        root / f"{SESSION_TEMPROOT_PREFIX}424242-{index}" for index in range(MAX_SESSION_WRAPPERS)
    ]
    try:
        for wrapper in created:
            wrapper.mkdir()
        ample = _statvfs(f_files=1_048_576, f_favail=MIN_FREE_INODES)
        done = _run_gate_probe(
            collectonly=False,
            basetemp=None,
            cwd=str(tmp_path),
            exact_paths={},
            default=ample,
            temproot=str(root),
        )
        assert done.returncode == 4
        assert "REFUSED ENVIRONMENT-ADMISSION" in done.stdout
        assert "retention budget" in done.stdout
        assert "ADMITTED" not in done.stdout
    finally:
        for wrapper in created:
            shutil.rmtree(wrapper, ignore_errors=True)
        shutil.rmtree(root, ignore_errors=True)


# --- F15: suite-final outer-session state readback --------------------------


def _assert_outer_session_ownership(pytestconfig: pytest.Config) -> None:
    """F15 state assertion, mode derived INDEPENDENTLY from the pytest
    config (not from the ownership globals being validated): an explicit
    --basetemp session must own NO wrapper with no stale fields; a
    wrapper-managed session must own a live wrapper with coherent
    identity, canonical parent, override flag and env entry, and an
    original-override record that is either absent or a path other than
    the wrapper itself."""
    import conftest

    wrapper = conftest._session_temproot
    if getattr(pytestconfig.option, "basetemp", None):
        assert wrapper is None, "explicit --basetemp session must not own a wrapper"
        assert conftest._session_temproot_identity is None
        assert conftest._session_temproot_parent is None
        assert conftest._session_temproot_generated_override is False
        assert conftest._session_original_temproot is None
        return
    # Wrapper-managed session: a wrapper MUST exist — a cleared ownership
    # state here is contamination, not an alternative mode.
    assert wrapper is not None, "wrapper-managed session must own a wrapper"
    observed = os.lstat(wrapper)
    assert conftest._session_temproot_identity == (observed.st_dev, observed.st_ino)
    assert conftest._session_temproot_parent == wrapper.parent
    assert conftest._session_temproot_generated_override is True
    original = conftest._session_original_temproot
    assert original is None or Path(original) != wrapper, (
        "original-override record must never point at the wrapper itself"
    )
    assert os.environ.get("PYTEST_DEBUG_TEMPROOT") == str(wrapper)


def test_outer_session_ownership_state_is_uncontaminated(pytestconfig: pytest.Config) -> None:
    """F15 in-process state readback: after every resource test above, the
    outer session's conftest ownership state is coherent with its mode and
    free of nested-test contamination. Post-sessionfinish filesystem
    cleanup readback is obtained externally by the gate driver, since a
    test running inside the active session cannot observe its own finish."""
    _assert_outer_session_ownership(pytestconfig)


def test_outer_session_sentinel_detects_cleared_state(pytestconfig: pytest.Config) -> None:
    """F15 negative control: the sentinel must FAIL when a wrapper-managed
    session's ownership globals are cleared (the previous fail-open defect
    classified cleared state as an explicit-basetemp session). State is
    saved and restored around the tampering."""
    import conftest

    if conftest._session_temproot is None:
        pytest.skip("explicit-basetemp session: negative control targets wrapper-managed mode")
    saved = (
        conftest._session_temproot,
        conftest._session_temproot_identity,
        conftest._session_temproot_generated_override,
        conftest._session_temproot_parent,
        conftest._session_original_temproot,
    )
    conftest._session_temproot = None
    conftest._session_temproot_identity = None
    conftest._session_temproot_parent = None
    conftest._session_temproot_generated_override = False
    try:
        with pytest.raises(AssertionError):
            _assert_outer_session_ownership(pytestconfig)
    finally:
        (
            conftest._session_temproot,
            conftest._session_temproot_identity,
            conftest._session_temproot_generated_override,
            conftest._session_temproot_parent,
            conftest._session_original_temproot,
        ) = saved


# --- F07 PID reuse + F08 explicit basetemp fail-closed ---------------------


def test_retention_budget_counts_recycled_pid_wrapper(tmp_path: Path) -> None:
    """A wrapper whose embedded pid is currently alive but started AFTER
    the wrapper was created (pid reuse) is still retained evidence and
    must consume the budget — a recycled pid must not silently exclude
    retained wrappers from the bound."""
    from conftest import (
        MAX_SESSION_WRAPPERS,
        SESSION_TEMPROOT_PREFIX,
        wrapper_retention_budget_failure,
    )

    # Correctly formatted, independently distinguishable fixtures: every
    # wrapper embeds a valid millisecond token that predates this
    # process's start, so the live pid is a RECYCLED pid and each wrapper
    # is retained evidence. If classification wrongly excluded any of
    # them, the count drops below the budget and no refusal fires — the
    # test fails, exposing the classification defect.
    recycled_tokens = [1_000_000 + 1_000 * index for index in range(MAX_SESSION_WRAPPERS)]
    wrappers = [
        tmp_path / f"{SESSION_TEMPROOT_PREFIX}{os.getpid()}-{token}" for token in recycled_tokens
    ]
    for wrapper in wrappers:
        wrapper.mkdir()
    message = wrapper_retention_budget_failure(tmp_path, listdir_fn=os.listdir)
    assert message is not None
    assert "ENVIRONMENT-ADMISSION" in message
    assert "retention budget" in message
    # Reclaim one; the remaining recycled wrappers stay below the budget.
    shutil.rmtree(wrappers[0])
    assert wrapper_retention_budget_failure(tmp_path, listdir_fn=os.listdir) is None


def test_lifecycle_existing_explicit_basetemp_refuses_fail_closed(
    tmp_path: Path,
) -> None:
    """F08: an explicit --basetemp pointing at a pre-existing, non-owned
    destination refuses fail-closed (exit 4) instead of allowing pytest
    to delete it; the foreign content survives our admission check."""
    destination = tmp_path / "pre-existing-foreign"
    destination.mkdir()
    marker = destination / "foreign-marker.txt"
    marker.write_text("must survive")
    ample = _statvfs(f_files=1_048_576, f_favail=MIN_FREE_INODES)
    done = _run_gate_probe(
        collectonly=False,
        basetemp=str(destination),
        cwd=str(tmp_path),
        exact_paths={},
        default=ample,
        temproot=None,
    )
    assert done.returncode == 4
    assert "REFUSED ENVIRONMENT-ADMISSION" in done.stdout
    assert "already exists" in done.stdout
    assert "ADMITTED" not in done.stdout
    assert marker.read_text() == "must survive"
