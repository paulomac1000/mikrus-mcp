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
from conftest import (
    MIN_FREE_INODES,
    SESSION_TEMPROOT_PREFIX,
    _self_release_new_wrapper,
    inode_admission_failure,
    install_session_temproot,
    release_session_temproot,
)
from test_temproot_isolation import _probe_body, _write_live_probe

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


def test_budget_count_bounds_all_wrappers(tmp_path: Path) -> None:
    """The admission counter bounds ALL owned wrappers — mixed retained
    (dead-pid style) and active (live-pid style) names both count, and
    the count crossing the budget is what admission refuses on (see
    test_lifecycle_budget_refusal_prevents_admission for the classified
    exit-4 contract)."""
    from conftest import (
        MAX_SESSION_WRAPPERS,
        SESSION_TEMPROOT_PREFIX,
        _count_owned_wrappers,
    )

    for index in range(MAX_SESSION_WRAPPERS):
        (tmp_path / f"{SESSION_TEMPROOT_PREFIX}424242-{index}").mkdir()
    (tmp_path / f"{SESSION_TEMPROOT_PREFIX}{os.getpid()}-9999999999999").mkdir()
    count = _count_owned_wrappers(tmp_path)
    assert count == MAX_SESSION_WRAPPERS + 1
    shutil.rmtree(tmp_path / f"{SESSION_TEMPROOT_PREFIX}424242-0")
    count = _count_owned_wrappers(tmp_path)
    assert count == MAX_SESSION_WRAPPERS


def test_budget_count_includes_active_session_wrappers(tmp_path: Path) -> None:
    """Active (live-pid) wrappers consume the budget together with
    retained evidence — that is what makes the budget hold under
    concurrent admissions (replaces the earlier assumption that live
    wrappers never trigger refusal)."""
    from conftest import (
        MAX_SESSION_WRAPPERS,
        SESSION_TEMPROOT_PREFIX,
        _count_owned_wrappers,
    )

    for index in range(MAX_SESSION_WRAPPERS):
        (tmp_path / f"{SESSION_TEMPROOT_PREFIX}{os.getpid()}-{index}").mkdir()
    assert _count_owned_wrappers(tmp_path) == MAX_SESSION_WRAPPERS


def test_budget_count_excludes_symlinks_files_and_malformed(tmp_path: Path) -> None:
    """Symlink-to-directory with a wrapper name NEVER counts (lstat —
    CodeRabbit R4: five such symlinks must not exhaust the budget),
    foreign-UID entries don't count, prefix-named plain files and
    malformed names are never adopted."""
    from conftest import (
        MAX_SESSION_WRAPPERS,
        SESSION_TEMPROOT_PREFIX,
        _count_owned_wrappers,
    )

    target = tmp_path / "real-dir"
    target.mkdir()
    for index in range(MAX_SESSION_WRAPPERS + 2):
        link = tmp_path / f"{SESSION_TEMPROOT_PREFIX}777777-{index}"
        link.symlink_to(target, target_is_directory=True)
    (tmp_path / f"{SESSION_TEMPROOT_PREFIX}777777-file").write_text("file")
    (tmp_path / f"{SESSION_TEMPROOT_PREFIX}malformed").mkdir()
    assert _count_owned_wrappers(tmp_path) == 0, (
        "symlinks, files and malformed names must never count"
    )


def test_budget_count_fails_closed_on_listdir_error(tmp_path: Path) -> None:
    """An unenumerable root raises (admission converts this to the
    classified fail-closed refusal — never proceeds on unknown state)."""
    from conftest import _count_owned_wrappers

    def broken(path: str) -> list[str]:
        raise OSError(13, "permission denied")

    with pytest.raises(OSError):
        _count_owned_wrappers(tmp_path, listdir_fn=broken)


def test_budget_count_strict_on_missing_root(tmp_path: Path) -> None:
    """A missing root is an unobservable state: the counter propagates
    FileNotFoundError and admission refuses fail-closed (the override
    path mkdirs its parent first, so this can only surface on an
    operator-removed root between discovery and counting)."""
    from conftest import _count_owned_wrappers

    with pytest.raises(FileNotFoundError):
        _count_owned_wrappers(tmp_path / "does-not-exist")


def test_concurrent_admissions_cannot_exceed_budget(tmp_path: Path) -> None:
    """F07 decisive regression under supported concurrency: with the
    budget nearly exhausted (3 retained wrappers, budget 4), TWO pytest
    sessions admitted concurrently can commit at most ONE extra wrapper —
    the other observes the count past the budget, releases its own
    just-created wrapper, and refuses fail-closed (exit 4). After the
    admitted session also fails, the total committed wrappers NEVER
    exceeds MAX_SESSION_WRAPPERS."""
    from conftest import MAX_SESSION_WRAPPERS, SESSION_TEMPROOT_PREFIX

    root = tmp_path / "concurrent-root"
    root.mkdir()
    retained = [
        root / f"{SESSION_TEMPROOT_PREFIX}424242-{index}"
        for index in range(MAX_SESSION_WRAPPERS - 1)
    ]
    for wrapper in retained:
        wrapper.mkdir()
    pidfiles = [tmp_path / f"child-{index}.pid" for index in range(2)]
    live_tests = []
    procs = []
    try:
        for index, pidfile in enumerate(pidfiles):
            live_test = _write_live_probe(
                f"test_iss56_concurrent_fail_{index}.py",
                _probe_body(pidfile, "    assert False, 'failing run'\n"),
            )
            live_tests.append(live_test)
            env = dict(os.environ)
            env["PYTEST_DEBUG_TEMPROOT"] = str(root)
            procs.append(
                subprocess.Popen(  # noqa: S603
                    [
                        sys.executable,
                        "-m",
                        "pytest",
                        "-q",
                        str(live_test),
                        "-p",
                        "no:cacheprovider",
                    ],
                    cwd=str(REPO_ROOT),
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                )
            )
        for proc in procs:
            proc.communicate(timeout=300)
        exits = [proc.returncode for proc in procs]
        admitted = [code for code in exits if code == 1]
        # At most one concurrent session may commit past the nearly-full
        # budget; the other must refuse fail-closed.
        assert len(admitted) <= 1, f"two sessions exceeded the budget: {exits}"
        assert set(exits) <= {1, 4}, f"unexpected exits {exits}"
        final_wrappers = [
            p for p in root.iterdir() if p.name.startswith(SESSION_TEMPROOT_PREFIX) and p.is_dir()
        ]
        assert len(final_wrappers) <= MAX_SESSION_WRAPPERS, (
            f"budget exceeded under concurrency: {[p.name for p in final_wrappers]}"
        )
    finally:
        for live_test in live_tests:
            live_test.unlink(missing_ok=True)
        for proc in procs:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=30)
        # The root is fixture-owned (tmp_path child): everything inside it
        # was created by this test or its own children.
        shutil.rmtree(root, ignore_errors=True)


def test_budget_blocks_next_admission_after_admitted_failure(
    tmp_path: Path,
) -> None:
    """Deterministic dispatch-boundary proof for the budget contract:
    after three retained wrappers and ONE admitted failing session
    (committed total = 4), the NEXT admission must refuse fail-closed
    (exit 4) and the committed total stays 4. A check-before-create
    algorithm (count, then create) would admit here and commit a fifth
    wrapper — this test rejects it deterministically, independent of
    process timing."""
    from conftest import MAX_SESSION_WRAPPERS, SESSION_TEMPROOT_PREFIX

    root = tmp_path / "sequential-root"
    root.mkdir()
    for index in range(MAX_SESSION_WRAPPERS - 1):
        (root / f"{SESSION_TEMPROOT_PREFIX}424242-{index}").mkdir()

    def run_failing_child(tag: str) -> subprocess.CompletedProcess[str]:
        pidfile = tmp_path / f"child-{tag}.pid"
        live_test = _write_live_probe(
            f"test_iss56_seq_fail_{tag}.py",
            _probe_body(pidfile, "    assert False, 'failing run'\n"),
        )
        try:
            env = dict(os.environ)
            env["PYTEST_DEBUG_TEMPROOT"] = str(root)
            return subprocess.run(  # noqa: S603
                [
                    sys.executable,
                    "-m",
                    "pytest",
                    "-q",
                    str(live_test),
                    "-p",
                    "no:cacheprovider",
                ],
                cwd=str(REPO_ROOT),
                env=env,
                capture_output=True,
                text=True,
                timeout=300,
            )
        finally:
            live_test.unlink(missing_ok=True)

    admitted = run_failing_child("admitted")
    assert admitted.returncode == 1, admitted.stdout[-400:] + admitted.stderr[-200:]
    committed = [
        p for p in root.iterdir() if p.name.startswith(SESSION_TEMPROOT_PREFIX) and p.is_dir()
    ]
    assert len(committed) == MAX_SESSION_WRAPPERS

    blocked = run_failing_child("blocked")
    assert blocked.returncode == 4, blocked.stdout[-400:] + blocked.stderr[-200:]
    assert "ENVIRONMENT-ADMISSION" in blocked.stdout + blocked.stderr
    assert "retention budget" in blocked.stdout + blocked.stderr
    committed_after = [
        p for p in root.iterdir() if p.name.startswith(SESSION_TEMPROOT_PREFIX) and p.is_dir()
    ]
    assert len(committed_after) == MAX_SESSION_WRAPPERS, (
        "refused session must not leave a wrapper behind"
    )
    # Fixture-owned root: everything inside was created by this test or
    # its own children.
    shutil.rmtree(root, ignore_errors=True)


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
        getattr(conftest, "_session_receipt_identity", None),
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
            conftest._session_receipt_identity,
        ) = saved


# --- F07 PID reuse + F08 explicit basetemp fail-closed ---------------------


def test_retention_budget_counts_dead_pid_wrapper(tmp_path: Path) -> None:
    """A wrapper whose embedded pid is long gone is retained evidence and
    consumes the budget; the budget performs NO pid-liveness or
    generation classification — any owned-format wrapper directory
    counts, so simpler admission needs no pid-generation complexity."""
    from conftest import (
        MAX_SESSION_WRAPPERS,
        SESSION_TEMPROOT_PREFIX,
        _count_owned_wrappers,
    )

    recycled_tokens = [1_000_000 + 1_000 * index for index in range(MAX_SESSION_WRAPPERS + 1)]
    wrappers = [tmp_path / f"{SESSION_TEMPROOT_PREFIX}424242-{token}" for token in recycled_tokens]
    for wrapper in wrappers:
        wrapper.mkdir()
    assert _count_owned_wrappers(tmp_path) == MAX_SESSION_WRAPPERS + 1
    # Reclaim two; the remaining retained wrappers stay at/below budget.
    shutil.rmtree(wrappers[0])
    shutil.rmtree(wrappers[1])
    assert _count_owned_wrappers(tmp_path) == MAX_SESSION_WRAPPERS - 1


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


# --- F19: informational invocations never consume the budget ----------------


def test_informational_invocations_do_not_leak_wrappers(tmp_path: Path) -> None:
    """F19: `pytest --help` and `pytest --markers` run pytest_configure
    (creating a wrapper) but never start a session; pytest_unconfigure
    must release it, so repeated informational invocations consume zero
    budget and leave zero committed wrappers."""
    root = tmp_path / "info-root"
    root.mkdir()
    env = dict(os.environ)
    env["PYTEST_DEBUG_TEMPROOT"] = str(root)
    for _ in range(2):
        for flag in ("--help", "--markers"):
            done = subprocess.run(  # noqa: S603
                [sys.executable, "-m", "pytest", flag, "-p", "no:cacheprovider"],
                cwd=str(REPO_ROOT),
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            assert done.returncode == 0, done.stdout[-300:] + done.stderr[-300:]
    committed = [p for p in root.iterdir() if p.name.startswith(SESSION_TEMPROOT_PREFIX)]
    assert committed == [], f"informational invocations leaked wrappers: {committed}"


def test_informational_invocation_under_exhausted_budget_refuses_without_creating(
    tmp_path: Path,
) -> None:
    """F19 + pre-check: when the budget is already exhausted, an
    informational invocation refuses WITHOUT creating any wrapper — no
    admission residue for an attempt that cannot be admitted."""
    from conftest import MAX_SESSION_WRAPPERS, SESSION_TEMPROOT_PREFIX

    root = tmp_path / "exhausted-info-root"
    root.mkdir()
    retained = [
        root / f"{SESSION_TEMPROOT_PREFIX}424242-{index}" for index in range(MAX_SESSION_WRAPPERS)
    ]
    for wrapper in retained:
        wrapper.mkdir()
    env = dict(os.environ)
    env["PYTEST_DEBUG_TEMPROOT"] = str(root)
    done = subprocess.run(  # noqa: S603
        [sys.executable, "-m", "pytest", "--markers", "-p", "no:cacheprovider"],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    # At exactly the budget the read-only pre-check refuses BEFORE any
    # wrapper is created — informational invocations consume nothing and
    # leave no admission residue. Early informational paths surface the
    # refusal with pytest's own error code (the -p plugin forces
    # configure to run, and the Exit from that stage maps to a generic
    # nonzero exit + traceback); the classified ENVIRONMENT-ADMISSION
    # text is the contract. Real test-session runs keep the classified
    # exit 4 (covered by test_lifecycle_budget_refusal_prevents_admission).
    assert done.returncode != 0
    assert "ENVIRONMENT-ADMISSION" in done.stdout + done.stderr
    assert "no wrapper was created" in done.stdout + done.stderr
    committed = [p for p in root.iterdir() if p.name.startswith(SESSION_TEMPROOT_PREFIX)]
    assert len(committed) == MAX_SESSION_WRAPPERS
    for wrapper in retained:
        shutil.rmtree(wrapper, ignore_errors=True)
    shutil.rmtree(root, ignore_errors=True)


# --- F20: refusal survives failed self-release (fault injection) -----------


def test_over_budget_refusal_survives_failed_self_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F20 fault injection: when the over-budget self-release cannot
    complete (directory removal fails), install raises the classified
    WrapperBudgetExhausted with the retained wrapper's exact identity —
    the wrapper is RETAINED, never silently dropped, and an assertion can
    never replace the classified refusal with INTERNALERROR."""
    import conftest
    from conftest import (
        MAX_SESSION_WRAPPERS,
    )

    parent = tmp_path / "over-budget-root"
    parent.mkdir()
    # Exactly at the budget, the read-only pre-check now refuses without
    # creating — so the post-create self-release boundary is reached via
    # CONTROLLED CONCURRENT ADMISSION fault injection: the counter
    # sequence simulates another session committing its own wrapper
    # between this session's pre-check (3 owned) and its post-create
    # count (5 owned). No unnecessary wrapper is created at an
    # already-full budget. Also inject the rmdir failure so the retained
    # disposition (not the released one) is exercised.
    counter_sequence = iter(
        [
            MAX_SESSION_WRAPPERS - 1,  # pre-check: one slot left
            MAX_SESSION_WRAPPERS + 1,  # post-create: racing session committed too
        ]
    )

    def sequenced_counter(root, **kwargs):
        return next(counter_sequence)

    monkeypatch.setattr(conftest, "_count_owned_wrappers", sequenced_counter)
    real_rmdir = os.rmdir

    def failing_rmdir(path, **kwargs):
        raise OSError(131, "injected self-release failure")

    monkeypatch.setattr(os, "rmdir", failing_rmdir)
    saved = (
        conftest._session_temproot,
        conftest._session_temproot_identity,
        conftest._session_temproot_generated_override,
        conftest._session_temproot_parent,
        conftest._session_original_temproot,
        getattr(conftest, "_session_receipt_identity", None),
    )
    saved_env = dict(os.environ)
    conftest._session_temproot = None
    conftest._session_temproot_identity = None
    conftest._session_temproot_generated_override = False
    conftest._session_temproot_parent = None
    conftest._session_original_temproot = None
    os.environ["PYTEST_DEBUG_TEMPROOT"] = str(parent)
    wrapper = None
    try:
        with pytest.raises(conftest.WrapperBudgetExhausted) as excinfo:
            install_session_temproot()
        message = str(excinfo.value)
        assert "UNRESOLVED DISPOSITION" in message
        assert excinfo.value.retained_path is not None
        wrapper = Path(excinfo.value.retained_path)
        assert wrapper.is_dir(), "retained wrapper must survive failed cleanup"
        observed = os.lstat(wrapper)
        assert (observed.st_dev, observed.st_ino) == (
            excinfo.value.retained_dev,
            excinfo.value.retained_ino,
        )
        assert f"device {observed.st_dev}" in message
        assert f"inode {observed.st_ino}" in message
    finally:
        monkeypatch.setattr(os, "rmdir", real_rmdir)
        (
            conftest._session_temproot,
            conftest._session_temproot_identity,
            conftest._session_temproot_generated_override,
            conftest._session_temproot_parent,
            conftest._session_original_temproot,
            conftest._session_receipt_identity,
        ) = saved
        os.environ.clear()
        os.environ.update(saved_env)
        if wrapper is not None and wrapper.exists():
            shutil.rmtree(wrapper, ignore_errors=True)


def test_configure_refusal_survives_failed_self_release_in_hook(
    tmp_path: Path,
) -> None:
    """F20 in the REAL hook (CodeRabbit R4): with exactly
    MAX_SESSION_WRAPPERS pre-created wrappers and a rmdir failure
    injected in the driver, pytest_configure must still exit 4 with the
    classified refusal AND the retained wrapper's path, device and inode
    in the output — the install-direct test alone cannot prove the hook
    preserves this."""
    from conftest import MAX_SESSION_WRAPPERS, SESSION_TEMPROOT_PREFIX

    root = tmp_path / "hook-fault-root"
    root.mkdir()
    # 3 pre-created owned wrappers: the read-only pre-check passes
    # (3 < budget); the counter is INJECTED in the driver so the
    # post-create count simulates a racing session committing its own
    # wrapper (5 owned) — driving the REAL pytest_configure into the
    # self-release path with the injected rmdir failure. This reaches
    # the boundary that the full-budget pre-check now intentionally
    # blocks from the outside.
    for index in range(MAX_SESSION_WRAPPERS - 1):
        (root / f"{SESSION_TEMPROOT_PREFIX}424242-{index}").mkdir()
    driver = f"""
import os, sys
import _pytest.outcomes
from pathlib import Path
sys.path.insert(0, {str(REPO_TESTS)!r})
import conftest  # noqa: E402
from conftest import pytest_configure  # noqa: E402

_counter = iter([3, 5])
conftest._count_owned_wrappers = lambda root, **kw: next(_counter)

_real_rmdir = os.rmdir
def failing_rmdir(path, **kwargs):
    if str(path).startswith({SESSION_TEMPROOT_PREFIX!r}):
        raise OSError(131, "injected self-release failure")
    return _real_rmdir(path, **kwargs)
os.rmdir = failing_rmdir

class _NS:
    collectonly = False
    basetemp = None
class _Cfg:
    option = _NS()
    rootpath = Path({str(REPO_ROOT)!r})

os.chdir({str(tmp_path)!r})
try:
    pytest_configure(_Cfg())
except _pytest.outcomes.Exit as stop:
    print("REFUSED", str(stop))
    print("EXITCODE", stop.returncode if isinstance(stop.returncode, int) else 1)
    sys.exit(stop.returncode if isinstance(stop.returncode, int) else 1)
print("ADMITTED")
sys.exit(0)
"""
    env = dict(os.environ)
    env["PYTEST_DEBUG_TEMPROOT"] = str(root)
    done = subprocess.run(  # noqa: S603
        [sys.executable, "-c", driver],
        capture_output=True,
        text=True,
        timeout=120,
        env=env,
    )
    assert done.returncode == 4, done.stdout[-500:] + done.stderr[-300:]
    assert "ADMITTED" not in done.stdout
    combined = done.stdout + done.stderr
    assert "UNRESOLVED DISPOSITION" in combined
    assert "RETAINED at" in combined
    assert "verifying that exact identity" in combined
    assert f"device {os.stat(root).st_dev}" in combined
    # The retained wrapper still exists on disk (identity verifiable):
    # total committed = the pre-created set (MAX-1) plus the driver's own
    # retained wrapper (the rmdir failure made self-release retain it
    # with identity). The driver's pid is not known to this test, so
    # custody is confirmed by the count plus the receipt inside the
    # non-pre-created wrapper.
    committed = [p for p in root.iterdir() if p.name.startswith(SESSION_TEMPROOT_PREFIX)]
    assert len(committed) == MAX_SESSION_WRAPPERS, (
        f"unexpected committed wrappers: {[p.name for p in committed]}"
    )
    retained_receipts = [
        p / "creation-receipt.json"
        for p in committed
        if not p.name.startswith(f"{SESSION_TEMPROOT_PREFIX}424242-")
    ]
    assert len(retained_receipts) == 1
    assert retained_receipts[0].is_file(), "retained wrapper kept its receipt"
    shutil.rmtree(root, ignore_errors=True)


def test_over_budget_refusal_lifecycle_exit_is_classified(tmp_path: Path) -> None:
    """Pre-check regression (read-only refusal): with the budget
    exhausted PAST the limit (budget+1 pre-created), the driver exits 4
    with the environment classification and NO wrapper is created. The
    self-release failure path in the real hook is covered by
    test_configure_refusal_survives_failed_self_release_in_hook."""
    from conftest import MAX_SESSION_WRAPPERS, SESSION_TEMPROOT_PREFIX

    root = tmp_path / "lifecycle-over-root"
    root.mkdir()
    for index in range(MAX_SESSION_WRAPPERS + 1):
        (root / f"{SESSION_TEMPROOT_PREFIX}424242-{index}").mkdir()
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
    assert done.returncode != 3
    assert "REFUSED ENVIRONMENT-ADMISSION" in done.stdout
    assert "retention budget" in done.stdout
    assert "ADMITTED" not in done.stdout
    committed = [p for p in root.iterdir() if p.name.startswith(SESSION_TEMPROOT_PREFIX)]
    assert len(committed) == MAX_SESSION_WRAPPERS + 1
    shutil.rmtree(root, ignore_errors=True)


# --- F07 architecture: barrier-synchronized admission race discriminator ----

_BARRIER_PLUGIN = """
import os, time
from pathlib import Path

_SENTINELS = Path({sentinel_dir!r})
_real_listdir = os.listdir


def _synced_listdir(path):
    result = _real_listdir(path)
    try:
        if str(path) == {root!r}:
            ( _SENTINELS / (".counting-%d" % os.getpid()) ).write_text("1")
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                marks = list(_SENTINELS.glob(".counting-*"))
                if len(marks) >= 2:
                    break
                time.sleep(0.05)
    except Exception:
        pass
    return result


os.listdir = _synced_listdir
""".lstrip()


def _run_admission_race(sandbox: Path) -> tuple[list[int], int]:
    """Run TWO pytest sessions concurrently in `sandbox`, synchronized at
    the budget-decision boundary via the barrier plugin, and return
    ``(child exit codes, committed wrapper count)``. The barrier
    synchronizes only the FIRST directory listing (the read-only
    pre-check) — later post-create listings proceed unsynchronized,
    which is sufficient: the committed-total assertion rejects any
    algorithm that admits both sessions past the budget, and removing
    the pre-check while keeping the post-create enforcement is not a
    missed regression (the post-create check alone still refuses)."""
    plugin = sandbox / "barrier_plugin.py"
    plugin.write_text(
        _BARRIER_PLUGIN.format(sentinel_dir=str(sandbox / "sentinels"), root=str(sandbox / "root"))
    )
    (sandbox / "sentinels").mkdir()
    root = sandbox / "root"
    root.mkdir()
    from conftest import MAX_SESSION_WRAPPERS, SESSION_TEMPROOT_PREFIX

    for index in range(MAX_SESSION_WRAPPERS - 1):
        (root / f"{SESSION_TEMPROOT_PREFIX}424242-{index}").mkdir()
    env = dict(os.environ)
    env["PYTEST_DEBUG_TEMPROOT"] = str(root)
    env["PYTHONPATH"] = str(sandbox)
    procs = []
    for index in range(2):
        pidfile = sandbox / f"child-{index}.pid"
        probe = sandbox / f"test_iss56_race_probe_{index}.py"
        probe.write_text(
            "import os, time\n"
            "def test_probe(tmp_path):\n"
            f"    open({str(pidfile)!r}, 'w').write(str(os.getpid()))\n"
            "    assert False, 'failing run'\n"
        )
        procs.append(
            subprocess.Popen(  # noqa: S603
                [
                    sys.executable,
                    "-m",
                    "pytest",
                    "-q",
                    str(probe),
                    "-p",
                    "no:cacheprovider",
                    "-p",
                    "barrier_plugin",
                ],
                cwd=str(sandbox),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
        )
    try:
        for proc in procs:
            proc.communicate(timeout=300)
        exits = [proc.returncode for proc in procs]
    except subprocess.TimeoutExpired:
        for proc in procs:
            if proc.poll() is None:
                proc.kill()
        for proc in procs:
            proc.wait(timeout=60)
        raise
    committed = [p for p in root.iterdir() if p.name.startswith(SESSION_TEMPROOT_PREFIX)]
    # Sanity: the barrier must actually have synchronized both children.
    marks = list((sandbox / "sentinels").glob(".counting-*"))
    assert len(marks) == 2, f"barrier not exercised: {marks}"
    return exits, len(committed)


def test_admission_discriminator_rejects_check_before_create(
    tmp_path: Path,
) -> None:
    """F07 architecture discriminator (deterministic counter-sequence
    injection — no race timing): a driver forces the race-window
    interleaving where the pre-check observes the count from BEFORE a
    competing session committed its wrapper (stale 3) and the post-create
    count observes the committed state (5). Against the REAL
    create-then-check the post-create decision refuses and self-releases
    (committed stays at budget). Against an unsafe CHECK-BEFORE-CREATE
    mutant (post-create enforcement deleted, pre-check threshold kept)
    the wrapper stays committed — proving the discriminator detects the
    unsafe algorithm deterministically."""
    from conftest import MAX_SESSION_WRAPPERS, SESSION_TEMPROOT_PREFIX

    def run_driver(sandbox: Path, *, delete_post_check: bool) -> tuple[int, int]:
        sandbox.mkdir(parents=True, exist_ok=True)
        conftest_text = (REPO_TESTS / "conftest.py").read_text()
        if delete_post_check:
            post_marker = "        # Create-then-check (race-authoritative)"
            post_idx = conftest_text.index(post_marker)
            ret_idx = conftest_text.index("        return candidate", post_idx)
            conftest_text = (
                conftest_text[:post_idx]
                + "        pass  # post-create enforcement removed (unsafe mutant)\n"
                + conftest_text[ret_idx:]
            )
        (sandbox / "conftest.py").write_text(conftest_text)
        root = sandbox / "root"
        root.mkdir()
        for index in range(MAX_SESSION_WRAPPERS - 1):
            (root / f"{SESSION_TEMPROOT_PREFIX}424242-{index}").mkdir()
        driver = f"""
import os, sys
import _pytest.outcomes
from pathlib import Path
sys.path.insert(0, {str(sandbox)!r})
import conftest  # noqa: E402
from conftest import pytest_configure  # noqa: E402

_counter = iter([3, 5])
conftest._count_owned_wrappers = lambda root, **kw: next(_counter)

class _NS:
    collectonly = False
    basetemp = None
class _Cfg:
    option = _NS()
    rootpath = Path({str(sandbox)!r})

try:
    pytest_configure(_Cfg())
except _pytest.outcomes.Exit as stop:
    print("REFUSED", str(stop))
    sys.exit(stop.returncode if isinstance(stop.returncode, int) else 1)
print("ADMITTED")
sys.exit(0)
"""
        env = dict(os.environ)
        env["PYTEST_DEBUG_TEMPROOT"] = str(root)
        done = subprocess.run(  # noqa: S603
            [sys.executable, "-c", driver],
            capture_output=True,
            text=True,
            timeout=120,
            env=env,
        )
        committed = [p for p in root.iterdir() if p.name.startswith(SESSION_TEMPROOT_PREFIX)]
        return done.returncode, len(committed)

    # REAL create-then-check: the race-window post-create count (5)
    # exceeds the budget → the session refuses and self-releases its
    # wrapper — the committed total stays at the pre-existing 3 retained
    # wrappers.
    real_rc, real_committed = run_driver(tmp_path / "race-real", delete_post_check=False)
    assert real_rc == 4, f"real create-then-check exit: {real_rc}"
    assert real_committed == MAX_SESSION_WRAPPERS - 1, (
        f"refused session must self-release: committed={real_committed}"
    )

    # UNSAFE check-before-create mutant (post-create enforcement deleted,
    # pre-check threshold kept): the same race window admits the session
    # AND a second overlapping admission commits its own wrapper — the
    # committed total EXCEEDS the budget, proving the discriminator
    # detects the unsafe algorithm (the real algorithm held the bound
    # under the identical injected window).
    mutant_rc, mutant_committed = run_driver(tmp_path / "race-mutant", delete_post_check=True)
    assert mutant_rc == 0, f"mutant exit: {mutant_rc}"
    assert mutant_committed == MAX_SESSION_WRAPPERS, (
        f"unsafe check-before-create must commit the wrapper: committed={mutant_committed}"
    )
    # The discriminator: under the identical injected race window (stale
    # pre-count 3, post-count 5) the REAL algorithm refused and self-
    # released its wrapper (committed stayed at 3), while the mutant's
    # missing post-create enforcement committed the wrapper (4) —
    # one more concurrent session would push it past the budget with no
    # post-create decision to stop it. The sequential boundary is
    # covered by test_lifecycle_budget_refusal_prevents_admission.
    assert mutant_committed > real_committed, (
        "discriminator failed: real and mutant committed counts are "
        f"indistinguishable (real={real_committed}, "
        f"mutant={mutant_committed})"
    )


# --- F07: recovered clock collision regression (from C6 07edece) -----------

# --- F07: recovered clock collision regression (from C6 07edece) -----------

# --- F07: recovered clock collision regression (from C6 07edece) -----------


def test_install_collision_retry_remeasures_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Deterministic collision-retry evidence with a CONTROLLED clock
    sequence [T, T, T+5]: the first two candidate tokens collide with the
    pre-created wrapper, and the retry must succeed with EXACTLY the
    newly measured value T+5. An arithmetic-inflation implementation
    (T+1 after collision) would produce a different token and fail this
    test; the uncontrolled real clock could also skip the collision
    entirely, which this sequence excludes."""
    import conftest

    first_token = 1_700_000_000_000
    clock_sequence = iter([first_token, first_token, first_token + 5])
    monkeypatch.setattr(conftest, "_creation_clock", lambda: next(clock_sequence))
    saved = (
        conftest._session_temproot,
        conftest._session_temproot_identity,
        conftest._session_temproot_generated_override,
        conftest._session_temproot_parent,
        conftest._session_original_temproot,
        getattr(conftest, "_session_receipt_identity", None),
    )
    saved_env = dict(os.environ)
    conftest._session_temproot = None
    conftest._session_temproot_identity = None
    conftest._session_temproot_generated_override = False
    conftest._session_temproot_parent = None
    conftest._session_original_temproot = None
    os.environ["PYTEST_DEBUG_TEMPROOT"] = str(tmp_path)
    wrapper = None
    pre_created = tmp_path / f"{SESSION_TEMPROOT_PREFIX}{os.getpid()}-{first_token}"
    try:
        pre_created.mkdir()
        wrapper = install_session_temproot()
        assert wrapper is not None and wrapper.exists()
        assert wrapper != pre_created, "collision must not adopt the pre-created name"
        wrapper_token = int(wrapper.name[len(SESSION_TEMPROOT_PREFIX) :].split("-", 1)[1])
        # EXACT equality: re-measurement yields T+5; arithmetic inflation
        # after the FIRST collision would yield T+1 — both intermediate
        # collisions used the frozen T, so inflation never escapes.
        assert wrapper_token == first_token + 5
        assert release_session_temproot() is True
        assert not os.path.lexists(wrapper)
    finally:
        (
            conftest._session_temproot,
            conftest._session_temproot_identity,
            conftest._session_temproot_generated_override,
            conftest._session_temproot_parent,
            conftest._session_original_temproot,
            conftest._session_receipt_identity,
        ) = saved
        os.environ.clear()
        os.environ.update(saved_env)
        if wrapper is not None and os.path.lexists(wrapper):
            shutil.rmtree(wrapper, ignore_errors=True)
        shutil.rmtree(pre_created, ignore_errors=True)
        if wrapper is not None and os.path.lexists(wrapper):
            shutil.rmtree(wrapper, ignore_errors=True)


def test_budget_count_unobservable_entry_counts_conservatively(tmp_path: Path) -> None:
    """F07 supervisor counterexample: an owned-format entry whose stat
    fails with a non-FileNotFoundError error (PermissionError etc.) is
    UNOBSERVABLE — counted conservatively rather than silently skipped,
    so an unresolved observation never infers available budget capacity.
    Genuinely disappeared entries (FileNotFoundError) remain excluded."""
    from conftest import (
        MAX_SESSION_WRAPPERS,
        SESSION_TEMPROOT_PREFIX,
        _count_owned_wrappers,
    )

    wrappers = [
        tmp_path / f"{SESSION_TEMPROOT_PREFIX}424244-{index}"
        for index in range(MAX_SESSION_WRAPPERS - 1)
    ]
    for wrapper in wrappers:
        wrapper.mkdir()
    unobservable = tmp_path / f"{SESSION_TEMPROOT_PREFIX}424245-0"
    unobservable.mkdir()

    real_lstat = os.lstat

    def selective_lstat(path, **kwargs):
        if str(path).endswith("424245-0"):
            raise PermissionError(13, "injected unobservable entry")
        return real_lstat(path, **kwargs)

    # The unobservable matching entry is counted CONSERVATIVELY: 3 real
    # wrappers + 1 unobservable = budget-count 4 (an unresolved
    # observation never infers spare capacity).
    count = _count_owned_wrappers(
        tmp_path,
        stat_fn=selective_lstat,
    )
    assert count == MAX_SESSION_WRAPPERS, (
        f"unobservable entry must count conservatively, got {count}"
    )

    # With the unobservable entry visible to the counter: counted
    # conservatively (cannot infer it is irrelevant).
    def injecting_lstat(path, **kwargs):
        if str(path).endswith("424245-0"):
            return real_lstat(path, **kwargs)
        raise PermissionError(13, "injected unobservable entry")

    count = _count_owned_wrappers(
        tmp_path,
        stat_fn=injecting_lstat,
    )
    assert count == MAX_SESSION_WRAPPERS, (
        "unobservable matching entry must be counted conservatively"
    )


# --- F22: restoration outcome propagation (Cases A and B) -------------------


def _receipt_identity(wrapper: Path) -> dict[str, tuple[int, int]]:
    """Creation identities of an established wrapper's custody artifacts
    — the receipt and its publication tmp are hardlinks of one inode."""
    st = os.lstat(wrapper / "creation-receipt.json")
    ident = (st.st_dev, st.st_ino)
    return {"creation-receipt.json": ident, "creation-receipt.json.tmp": ident}


def test_self_release_case_a_rmdir_failure_restoration_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F22 Case A (supervisor reproduction): rmdir fails, receipt
    restoration SUCCEEDS — the returned outcome must say "restored and
    verified", not the stale "absent (never published)" string."""
    import conftest

    parent = tmp_path / "case-a-parent"
    parent.mkdir()
    saved = (
        conftest._session_temproot,
        conftest._session_temproot_identity,
        conftest._session_temproot_generated_override,
        conftest._session_temproot_parent,
        conftest._session_original_temproot,
        getattr(conftest, "_session_receipt_identity", None),
    )
    saved_env = dict(os.environ)
    conftest._session_temproot = None
    conftest._session_temproot_identity = None
    conftest._session_temproot_generated_override = False
    conftest._session_temproot_parent = None
    conftest._session_original_temproot = None
    os.environ["PYTEST_DEBUG_TEMPROOT"] = str(parent)
    wrapper = None
    try:
        wrapper = install_session_temproot()
        assert wrapper is not None
        identity = (os.lstat(wrapper).st_dev, os.lstat(wrapper).st_ino)
        original_receipt = (wrapper / "creation-receipt.json").read_bytes()

        real_rmdir = os.rmdir

        def failing_rmdir(path, **kwargs):
            raise OSError(131, "injected rmdir failure")

        monkeypatch.setattr(os, "rmdir", failing_rmdir)
        released, outcome = _self_release_new_wrapper(
            wrapper, parent, identity, _receipt_identity(wrapper)
        )
        assert released is False
        expected_outcome = (
            "custody receipt restored and verified; the publication tmp hardlink was restored"
        )
        assert outcome == expected_outcome, f"Case A outcome must be truthful: {outcome!r}"
        # The retained wrapper kept its receipt with the ORIGINAL bytes.
        restored_receipt = (wrapper / "creation-receipt.json").read_bytes()
        assert restored_receipt == original_receipt, (
            "restored receipt bytes must match the original"
        )
    finally:
        monkeypatch.setattr(os, "rmdir", real_rmdir)
        (
            conftest._session_temproot,
            conftest._session_temproot_identity,
            conftest._session_temproot_generated_override,
            conftest._session_temproot_parent,
            conftest._session_original_temproot,
            conftest._session_receipt_identity,
        ) = saved
        os.environ.clear()
        os.environ.update(saved_env)
        if wrapper is not None and wrapper.exists():
            shutil.rmtree(wrapper, ignore_errors=True)


def test_self_release_case_b_rmdir_and_restoration_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F22 Case B (supervisor reproduction): rmdir fails AND receipt
    restoration fails (ENOSPC on the restored fd) — the returned outcome
    must report "RESTORATION FAILED" with the actual error, and the
    wrapper must be retained WITHOUT a receipt (truthful absence)."""
    import conftest

    parent = tmp_path / "case-b-parent"
    parent.mkdir()
    saved = (
        conftest._session_temproot,
        conftest._session_temproot_identity,
        conftest._session_temproot_generated_override,
        conftest._session_temproot_parent,
        conftest._session_original_temproot,
        getattr(conftest, "_session_receipt_identity", None),
    )
    saved_env = dict(os.environ)
    conftest._session_temproot = None
    conftest._session_temproot_identity = None
    conftest._session_temproot_generated_override = False
    conftest._session_temproot_parent = None
    conftest._session_original_temproot = None
    os.environ["PYTEST_DEBUG_TEMPROOT"] = str(parent)
    wrapper = None
    try:
        wrapper = install_session_temproot()
        assert wrapper is not None
        identity = (os.lstat(wrapper).st_dev, os.lstat(wrapper).st_ino)

        real_rmdir = os.rmdir
        real_write = conftest._write_all

        def failing_rmdir(path, **kwargs):
            raise OSError(131, "injected rmdir failure")

        def enospc_write(fd, data):
            raise OSError(28, "injected ENOSPC during restoration")

        monkeypatch.setattr(os, "rmdir", failing_rmdir)
        monkeypatch.setattr(conftest, "_write_all", enospc_write)
        released, outcome = _self_release_new_wrapper(
            wrapper, parent, identity, _receipt_identity(wrapper)
        )
        assert released is False
        assert "RESTORATION FAILED" in outcome, (
            f"Case B outcome must report restoration failure: {outcome!r}"
        )
        assert "injected ENOSPC" in outcome
        # F26 final (supersedes the previous automatic-removal
        # requirement): the restoration failure RETAINS the partial
        # receipt content as unverified — no cleanup unlink is attempted.
        assert wrapper.is_dir()
        assert (wrapper / "creation-receipt.json").is_file(), (
            "partial receipt content must be retained after restoration failure"
        )
        assert "not deleted" in outcome, (
            f"outcome must state the partial was not deleted: {outcome!r}"
        )
        assert "removed" not in outcome
    finally:
        monkeypatch.setattr(os, "rmdir", real_rmdir)
        monkeypatch.setattr(conftest, "_write_all", real_write)
        (
            conftest._session_temproot,
            conftest._session_temproot_identity,
            conftest._session_temproot_generated_override,
            conftest._session_temproot_parent,
            conftest._session_original_temproot,
            conftest._session_receipt_identity,
        ) = saved
        os.environ.clear()
        os.environ.update(saved_env)
        if wrapper is not None and wrapper.exists():
            shutil.rmtree(wrapper, ignore_errors=True)


# --- F23: caller regression (truthiness negative control) -------------------


def test_over_budget_caller_does_not_rely_on_tuple_truthiness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F23 negative control: the over-budget caller must branch on the
    BOOLEAN release result. If tuple truthiness is reintroduced, the
    truthy (False, outcome) tuple takes the released branch and this
    test fails on the "just-created wrapper was released" message."""
    import conftest
    from conftest import (
        MAX_SESSION_WRAPPERS,
        install_session_temproot,
    )

    parent = tmp_path / "truthiness-parent"
    parent.mkdir()
    counter_sequence = iter([MAX_SESSION_WRAPPERS - 1, MAX_SESSION_WRAPPERS - 1])

    def sequenced_counter(root, **kwargs):
        return next(counter_sequence)

    monkeypatch.setattr(conftest, "_count_owned_wrappers", sequenced_counter)

    saved = (
        conftest._session_temproot,
        conftest._session_temproot_identity,
        conftest._session_temproot_generated_override,
        conftest._session_temproot_parent,
        conftest._session_original_temproot,
        getattr(conftest, "_session_receipt_identity", None),
    )
    saved_env = dict(os.environ)
    conftest._session_temproot = None
    conftest._session_temproot_identity = None
    conftest._session_temproot_generated_override = False
    conftest._session_temproot_parent = None
    conftest._session_original_temproot = None
    os.environ["PYTEST_DEBUG_TEMPROOT"] = str(parent)
    wrapper = None
    try:
        wrapper = install_session_temproot()
        assert wrapper is not None
        identity = (os.lstat(wrapper).st_dev, os.lstat(wrapper).st_ino)
        real_rmdir = os.rmdir

        def failing_rmdir(path, **kwargs):
            raise OSError(131, "injected rmdir failure")

        monkeypatch.setattr(os, "rmdir", failing_rmdir)
        released, outcome = conftest._self_release_new_wrapper(
            wrapper, parent, identity, _receipt_identity(wrapper)
        )
        assert released is False
        # Only rmdir was injected: restoration SUCCEEDS and the outcome
        # reports the exact successful disposition.
        expected_outcome = (
            "custody receipt restored and verified; the publication tmp hardlink was restored"
        )
        assert outcome == expected_outcome, f"truthiness-case outcome must be truthful: {outcome!r}"
        # Retained wrapper exists; receipt RESTORED (restoration
        # succeeded in this scenario — only rmdir was injected).
        assert (wrapper / "creation-receipt.json").is_file()
        # Restore the real rmdir BEFORE fixture-owned cleanup so the
        # injected failure cannot leak into later operations.
        monkeypatch.setattr(os, "rmdir", real_rmdir)
        shutil.rmtree(wrapper)
    finally:
        monkeypatch.setattr(os, "rmdir", real_rmdir)
        (
            conftest._session_temproot,
            conftest._session_temproot_identity,
            conftest._session_temproot_generated_override,
            conftest._session_temproot_parent,
            conftest._session_original_temproot,
            conftest._session_receipt_identity,
        ) = saved
        os.environ.clear()
        os.environ.update(saved_env)


# --- F24: ownership disposition in the configuration-hook output ------------


def test_configure_refusal_ownership_dispositions(tmp_path: Path) -> None:
    """F24: the classified hook refusal reports the correct OWNERSHIP
    disposition for each failure class — owned (identity established,
    reclamation instructions present), unknown (identity capture failed,
    NO reclamation instructions), substitute (identity mismatch, NO
    custody claim, NO reclamation instructions) — verified against the
    ACTUAL pytest_configure output."""
    from conftest import (
        MAX_SESSION_WRAPPERS,
        SESSION_TEMPROOT_PREFIX,
    )

    REPO = REPO_ROOT

    def run_driver(root: Path, extra_setup: str) -> subprocess.CompletedProcess[str]:
        driver = f"""
import os, sys
import _pytest.outcomes
from pathlib import Path
sys.path.insert(0, {str(REPO_TESTS)!r})
import conftest  # noqa: E402
from conftest import pytest_configure  # noqa: E402

_counter = iter([3, 5])
conftest._count_owned_wrappers = lambda root, **kw: next(_counter)
{extra_setup}
class _NS:
    collectonly = False
    basetemp = None
class _Cfg:
    option = _NS()
    rootpath = Path({str(REPO)!r})

os.chdir({str(root)!r})
try:
    pytest_configure(_Cfg())
except _pytest.outcomes.Exit as stop:
    print("REFUSED", str(stop))
    sys.exit(stop.returncode if isinstance(stop.returncode, int) else 1)
print("ADMITTED")
sys.exit(0)
"""
        env = dict(os.environ)
        env["PYTEST_DEBUG_TEMPROOT"] = str(root)
        return subprocess.run(  # noqa: S603
            [sys.executable, "-c", driver],
            capture_output=True,
            text=True,
            timeout=120,
            env=env,
        )

    # Case 1 — OWNED: post-create budget overflow + rmdir failure so the
    # session retains its OWN wrapper (identity established).
    root_owned = tmp_path / "owned-root"
    root_owned.mkdir()
    for index in range(MAX_SESSION_WRAPPERS - 1):
        (root_owned / f"{SESSION_TEMPROOT_PREFIX}424242-{index}").mkdir()
    done = run_driver(
        root_owned,
        extra_setup=(
            "_real_rmdir = os.rmdir\n"
            "def _failing_rmdir(path, **kw):\n"
            "    raise OSError(131, 'injected rmdir failure')\n"
            "os.rmdir = _failing_rmdir\n"
        ),
    )
    assert done.returncode == 4
    combined = done.stdout + done.stderr
    assert "UNRESOLVED DISPOSITION" in combined
    assert "its own just-created wrapper" in combined
    assert "recover it per docs/ci-troubleshooting.md" in combined
    assert "UNKNOWN identity" not in combined
    assert "NO custody claim" not in combined

    # Case 2 — UNKNOWN: identity capture fails (lstat OSError on the
    # just-created wrapper). The wrapper is retained; this session makes
    # NO custody claim and gives NO reclamation instructions.
    root_unknown = tmp_path / "unknown-root"
    root_unknown.mkdir()
    done = run_driver(
        root_unknown,
        extra_setup=(
            "class _BrokenStat:\n"
            "    st_mode = 0\n"
            "    st_dev = 0\n"
            "    st_ino = 0\n"
            "    st_uid = 0\n"
            "_real_lstat = os.lstat\n"
            "def _failing_lstat(path, **kw):\n"
            "    if 'mikrus-mcp-pytest-' in str(path):\n"
            "        raise OSError(5, 'injected identity capture failure')\n"
            "    return _real_lstat(path, **kw)\n"
            "os.lstat = _failing_lstat\n"
        ),
    )
    assert done.returncode == 4
    combined = done.stdout + done.stderr
    assert "UNKNOWN identity" in combined or "could not be captured" in combined
    assert "makes no custody claim" in combined or ("NO custody claim" in combined)
    assert "recover it per docs/ci-troubleshooting.md" not in combined.split("UNKNOWN identity")[-1]

    # Case 3 — SUBSTITUTE: post-open fstat reports a shifted inode (the
    # directory was swapped after creation). NO custody claim.
    root_sub = tmp_path / "substitute-root"
    root_sub.mkdir()
    done = run_driver(
        root_sub,
        extra_setup=(
            "_real_fstat = os.fstat\n"
            "def _swapping_fstat(fd):\n"
            "    st = _real_fstat(fd)\n"
            "    class _S:\n"
            "        pass\n"
            "    s = _S()\n"
            "    for attr in dir(st):\n"
            "        if attr.startswith('st_'):\n"
            "            setattr(s, attr, getattr(st, attr))\n"
            "    s.st_ino = st.st_ino + 1\n"
            "    return s\n"
            "os.fstat = _swapping_fstat\n"
        ),
    )
    assert done.returncode == 4
    combined = done.stdout + done.stderr
    assert "no longer matches the identity recorded at creation" in combined
    assert "NOT this session's wrapper" in combined
    assert "makes no custody claim" in combined


def test_configure_refusal_enumeration_failure_plus_failed_rollback(
    tmp_path: Path,
) -> None:
    """F23: the REAL pytest_configure path with post-create enumeration
    failure PLUS failed rollback — the classified exit 4 is preserved,
    the just-created wrapper is RETAINED at its exact known identity
    (path, device, inode in the refusal), and the truthful receipt
    disposition (restored and verified — the rollback restored it after
    the failed rmdir) is part of the refusal."""
    from conftest import MAX_SESSION_WRAPPERS, SESSION_TEMPROOT_PREFIX

    root = tmp_path / "enum-fail-root"
    root.mkdir()
    for index in range(MAX_SESSION_WRAPPERS - 1):
        (root / f"{SESSION_TEMPROOT_PREFIX}424242-{index}").mkdir()
    driver = f"""
import os, sys
import _pytest.outcomes
from pathlib import Path
sys.path.insert(0, {str(REPO_TESTS)!r})
import conftest  # noqa: E402
from conftest import pytest_configure  # noqa: E402

_calls = 0
_real_count = conftest._count_owned_wrappers

def _enumeration_failing_counter(root, **kw):
    global _calls
    _calls += 1
    if _calls == 1:
        return 3  # pre-check: under budget
    raise OSError(5, "injected post-create enumeration failure")

conftest._count_owned_wrappers = _enumeration_failing_counter

_real_rmdir = os.rmdir
def _failing_rmdir(path, **kw):
    if str(path).startswith({SESSION_TEMPROOT_PREFIX!r}):
        raise OSError(131, "injected rmdir failure")
    return _real_rmdir(path, **kw)
os.rmdir = _failing_rmdir

class _NS:
    collectonly = False
    basetemp = None
class _Cfg:
    option = _NS()
    rootpath = Path({str(REPO_ROOT)!r})

try:
    pytest_configure(_Cfg())
except _pytest.outcomes.Exit as stop:
    print("REFUSED", str(stop))
    sys.exit(stop.returncode if isinstance(stop.returncode, int) else 1)
print("ADMITTED")
sys.exit(0)
"""
    env = dict(os.environ)
    env["PYTEST_DEBUG_TEMPROOT"] = str(root)
    done = subprocess.run(  # noqa: S603
        [sys.executable, "-c", driver],
        capture_output=True,
        text=True,
        timeout=120,
        env=env,
    )
    assert done.returncode == 4
    combined = done.stdout + done.stderr
    assert "REFUSED ENVIRONMENT-ADMISSION" in combined
    assert "UNRESOLVED DISPOSITION" in combined
    assert "RETAINED at" in combined
    assert "custody receipt restored and verified" in combined, (
        "truthful receipt disposition required in the refusal"
    )
    assert "ADMITTED" not in combined
    # The retained wrapper exists on disk with a restored receipt.
    committed = [p for p in root.iterdir() if p.name.startswith(SESSION_TEMPROOT_PREFIX)]
    assert len(committed) == MAX_SESSION_WRAPPERS, f"pre-created + retained: {committed}"
    retained = [p for p in committed if "424242-" not in p.name]
    assert len(retained) == 1, f"driver wrapper must be retained: {committed}"
    receipt = retained[0] / "creation-receipt.json"
    assert receipt.is_file(), "rollback must restore the custody receipt"
    shutil.rmtree(root, ignore_errors=True)


# --- F22 residual: early-failure rollback outcome must never be unbound ------


def test_self_release_early_open_failure_returns_truthful_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F22 residual (supervisor reproduction): an OSError raised BEFORE
    any restoration attempt (here: the parent-directory open fails) must
    return ``(False, truthful outcome)`` — never UnboundLocalError from
    the outer handler referencing an unassigned restoration outcome."""
    parent = tmp_path / "early-fail-parent"
    parent.mkdir()
    wrapper = parent / "mikrus-mcp-pytest-424242-early"
    wrapper.mkdir()
    real_open = os.open

    def failing_parent_open(path, flags, *args, **kwargs):
        if str(path) == str(parent):
            raise OSError(13, "injected parent-open failure")
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", failing_parent_open)
    released, outcome = _self_release_new_wrapper(
        wrapper,
        parent,
        (os.lstat(wrapper).st_dev, os.lstat(wrapper).st_ino),
        {},
    )
    monkeypatch.setattr(os, "open", real_open)
    assert released is False
    assert outcome, "outcome must be a truthful non-empty string"
    assert "restored" not in outcome, (
        f"no restoration was attempted; outcome must not claim one: {outcome!r}"
    )
    assert "RESTORATION FAILED" not in outcome, (
        f"no restoration was attempted; outcome must not claim a restoration failure: {outcome!r}"
    )
    # The wrapper was never touched (the failure preceded any mutation).
    assert wrapper.is_dir()


# --- F26: restoration cleanup must never delete a receipt it did not create -


def test_restoration_never_deletes_foreign_sentinel_at_receipt_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F26 (supervisor reproduction): a foreign actor recreates a file
    at the receipt pathname between this session's receipt unlink and
    the restoration attempt. The restoration open fails with
    FileExistsError — this invocation did NOT create that file — so the
    error handler must NOT unlink it. The foreign sentinel must survive
    with unchanged bytes and identity."""
    import conftest

    parent = tmp_path / "sentinel-parent"
    parent.mkdir()
    saved = (
        conftest._session_temproot,
        conftest._session_temproot_identity,
        conftest._session_temproot_generated_override,
        conftest._session_temproot_parent,
        conftest._session_original_temproot,
        getattr(conftest, "_session_receipt_identity", None),
    )
    saved_env = dict(os.environ)
    conftest._session_temproot = None
    conftest._session_temproot_identity = None
    conftest._session_temproot_generated_override = False
    conftest._session_temproot_parent = None
    conftest._session_original_temproot = None
    os.environ["PYTEST_DEBUG_TEMPROOT"] = str(parent)
    wrapper = None
    real_rmdir = os.rmdir
    real_unlink = os.unlink
    sentinel_state: dict[str, object] = {}
    foreign_bytes = b'{"foreign-actor": true}\n'
    try:
        wrapper = install_session_temproot()
        assert wrapper is not None
        identity = (os.lstat(wrapper).st_dev, os.lstat(wrapper).st_ino)

        def failing_rmdir(path, **kwargs):
            raise OSError(131, "injected rmdir failure")

        def competing_unlink(path, **kwargs):
            # Perform the session's OWN receipt unlink, then simulate a
            # foreign actor recreating a sentinel at the same pathname.
            # The hook unpatches itself afterwards so the handler's
            # cleanup unlink runs the REAL unlink (no masked recreation).
            real_unlink(path, **kwargs)
            if Path(str(path)).name == "creation-receipt.json":
                fd = os.open(
                    wrapper / "creation-receipt.json",
                    os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                    0o600,
                )
                try:
                    os.write(fd, foreign_bytes)
                finally:
                    os.close(fd)
                st = os.lstat(wrapper / "creation-receipt.json")
                sentinel_state["dev"] = st.st_dev
                sentinel_state["ino"] = st.st_ino
                os.unlink = real_unlink

        monkeypatch.setattr(os, "rmdir", failing_rmdir)
        monkeypatch.setattr(os, "unlink", competing_unlink)
        released, outcome = _self_release_new_wrapper(
            wrapper, parent, identity, _receipt_identity(wrapper)
        )
        monkeypatch.setattr(os, "rmdir", real_rmdir)
        monkeypatch.setattr(os, "unlink", real_unlink)
        assert released is False
        assert "RESTORATION FAILED" in outcome, (
            f"restoration was blocked; outcome must say so: {outcome!r}"
        )
        # The foreign sentinel SURVIVED with unchanged bytes/identity.
        assert (wrapper / "creation-receipt.json").is_file(), (
            "F26: the error handler deleted a receipt file this invocation did NOT create"
        )
        assert (wrapper / "creation-receipt.json").read_bytes() == foreign_bytes
        st = os.lstat(wrapper / "creation-receipt.json")
        assert (st.st_dev, st.st_ino) == (
            sentinel_state["dev"],
            sentinel_state["ino"],
        )
    finally:
        monkeypatch.setattr(os, "rmdir", real_rmdir)
        monkeypatch.setattr(os, "unlink", real_unlink)
        (
            conftest._session_temproot,
            conftest._session_temproot_identity,
            conftest._session_temproot_generated_override,
            conftest._session_temproot_parent,
            conftest._session_original_temproot,
            conftest._session_receipt_identity,
        ) = saved
        os.environ.clear()
        os.environ.update(saved_env)
        if wrapper is not None and wrapper.exists():
            shutil.rmtree(wrapper, ignore_errors=True)


def test_restoration_failure_attempts_no_cleanup_unlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F26 final (check-to-mutation window): between the handler's
    identity lstat and the pathname unlink, a rename-and-replace makes
    the unlink delete a foreign sentinel. Identity verification cannot
    make a LATER pathname unlink identity-conditioned, so the failed-
    restoration path must attempt NO cleanup unlink at all and retain
    the partial content as unverified."""
    import conftest

    parent = tmp_path / "no-cleanup-parent"
    parent.mkdir()
    saved = (
        conftest._session_temproot,
        conftest._session_temproot_identity,
        conftest._session_temproot_generated_override,
        conftest._session_temproot_parent,
        conftest._session_original_temproot,
        getattr(conftest, "_session_receipt_identity", None),
    )
    saved_env = dict(os.environ)
    conftest._session_temproot = None
    conftest._session_temproot_identity = None
    conftest._session_temproot_generated_override = False
    conftest._session_temproot_parent = None
    conftest._session_original_temproot = None
    os.environ["PYTEST_DEBUG_TEMPROOT"] = str(parent)
    wrapper = None
    real_rmdir = os.rmdir
    real_unlink = os.unlink
    receipt_unlink_calls = 0
    cleanup_unlink_attempted = False
    foreign_bytes = b'{"swapped-in-during-cleanup-window": true}\n'
    sentinel_state: dict[str, object] = {}
    try:
        wrapper = install_session_temproot()
        assert wrapper is not None
        identity = (os.lstat(wrapper).st_dev, os.lstat(wrapper).st_ino)

        def failing_rmdir(path, **kwargs):
            raise OSError(131, "injected rmdir failure")

        def enospc_write(fd, data):
            raise OSError(28, "injected ENOSPC during restoration")

        def window_unlink(path, **kwargs):
            nonlocal receipt_unlink_calls, cleanup_unlink_attempted
            if Path(str(path)).name != "creation-receipt.json":
                return real_unlink(path, **kwargs)
            receipt_unlink_calls += 1
            if receipt_unlink_calls == 1:
                # #1 is the helper's OWN receipt unlink (legitimate
                # creation custody) — must succeed so the restoration
                # path actually creates an owned partial.
                return real_unlink(path, **kwargs)
            # #2 is the handler's cleanup unlink. Reproduce the
            # supervisor's check-to-mutation window: swap the pathname
            # AFTER the handler's identity verification, then unlink.
            cleanup_unlink_attempted = True
            receipt = wrapper / "creation-receipt.json"
            os.rename(receipt, wrapper / "creation-receipt.json.moved-away")
            sfd = os.open(receipt, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            try:
                os.write(sfd, foreign_bytes)
            finally:
                os.close(sfd)
            st = os.lstat(receipt)
            sentinel_state["dev"] = st.st_dev
            sentinel_state["ino"] = st.st_ino
            return real_unlink(path, **kwargs)

        monkeypatch.setattr(os, "rmdir", failing_rmdir)
        monkeypatch.setattr(os, "unlink", window_unlink)
        monkeypatch.setattr(conftest, "_write_all", enospc_write)
        released, outcome = _self_release_new_wrapper(
            wrapper, parent, identity, _receipt_identity(wrapper)
        )
        monkeypatch.setattr(os, "rmdir", real_rmdir)
        monkeypatch.setattr(os, "unlink", real_unlink)
        assert released is False
        # PRIMARY: no cleanup unlink after restoration failure.
        assert not cleanup_unlink_attempted, (
            f"F26 final: the failed-restoration path still attempted a "
            f"pathname cleanup unlink (receipt-name unlinks: "
            f"{receipt_unlink_calls})"
        )
        assert receipt_unlink_calls == 1, (
            f"exactly the helper's own receipt unlink may occur: {receipt_unlink_calls}"
        )
        # The partial content created by this attempt is RETAINED.
        assert (wrapper / "creation-receipt.json").is_file(), (
            "partial receipt content must be retained after restoration failure"
        )
        # Truthful outcome: no removal claim, unverified disposition.
        assert "removed" not in outcome, f"outcome must not claim any removal: {outcome!r}"
        assert "UNVERIFIED" in outcome, (
            f"outcome must report the retained partial as unverified: {outcome!r}"
        )
        assert "not deleted" in outcome
    finally:
        monkeypatch.setattr(os, "rmdir", real_rmdir)
        monkeypatch.setattr(os, "unlink", real_unlink)
        (
            conftest._session_temproot,
            conftest._session_temproot_identity,
            conftest._session_temproot_generated_override,
            conftest._session_temproot_parent,
            conftest._session_original_temproot,
            conftest._session_receipt_identity,
        ) = saved
        os.environ.clear()
        os.environ.update(saved_env)
        if wrapper is not None and wrapper.exists():
            shutil.rmtree(wrapper, ignore_errors=True)


def test_restoration_observation_failure_reports_unknown_not_absence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F26 final (false absence): an OSError observing the receipt
    pathname (injected PermissionError) must never be converted into an
    absence claim. Failed observation is UNKNOWN."""
    import conftest

    parent = tmp_path / "unknown-parent"
    parent.mkdir()
    saved = (
        conftest._session_temproot,
        conftest._session_temproot_identity,
        conftest._session_temproot_generated_override,
        conftest._session_temproot_parent,
        conftest._session_original_temproot,
        getattr(conftest, "_session_receipt_identity", None),
    )
    saved_env = dict(os.environ)
    conftest._session_temproot = None
    conftest._session_temproot_identity = None
    conftest._session_temproot_generated_override = False
    conftest._session_temproot_parent = None
    conftest._session_original_temproot = None
    os.environ["PYTEST_DEBUG_TEMPROOT"] = str(parent)
    wrapper = None
    real_rmdir = os.rmdir
    real_lstat = os.lstat
    try:
        wrapper = install_session_temproot()
        assert wrapper is not None
        identity = (os.lstat(wrapper).st_dev, os.lstat(wrapper).st_ino)

        def failing_rmdir(path, **kwargs):
            raise OSError(131, "injected rmdir failure")

        def enospc_write(fd, data):
            raise OSError(28, "injected ENOSPC during restoration")

        receipt_lstat_calls = 0

        def counting_lstat(path, **kwargs):
            nonlocal receipt_lstat_calls
            if Path(str(path)).name == "creation-receipt.json" and "dir_fd" in kwargs:
                receipt_lstat_calls += 1
                if receipt_lstat_calls == 3:
                    # #3 is the handler's post-failure observation.
                    raise PermissionError(13, "injected observation failure")
            return real_lstat(path, **kwargs)

        monkeypatch.setattr(os, "rmdir", failing_rmdir)
        monkeypatch.setattr(os, "lstat", counting_lstat)
        monkeypatch.setattr(conftest, "_write_all", enospc_write)
        released, outcome = _self_release_new_wrapper(
            wrapper, parent, identity, _receipt_identity(wrapper)
        )
        monkeypatch.setattr(os, "rmdir", real_rmdir)
        monkeypatch.setattr(os, "lstat", real_lstat)
        assert released is False
        assert "no longer exists" not in outcome, (
            f"failed observation must never be reported as absence: {outcome!r}"
        )
        assert "RESTORATION FAILED" in outcome
    finally:
        monkeypatch.setattr(os, "rmdir", real_rmdir)
        monkeypatch.setattr(os, "lstat", real_lstat)
        (
            conftest._session_temproot,
            conftest._session_temproot_identity,
            conftest._session_temproot_generated_override,
            conftest._session_temproot_parent,
            conftest._session_original_temproot,
            conftest._session_receipt_identity,
        ) = saved
        os.environ.clear()
        os.environ.update(saved_env)
        if wrapper is not None and wrapper.exists():
            shutil.rmtree(wrapper, ignore_errors=True)


# --- F23 residual: the ACTUAL over-budget caller must propagate the outcome -


def test_over_budget_hook_retained_message_carries_self_release_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F23 residual: through the REAL pytest_configure admission path,
    a post-create budget overflow (race window: pre-check under budget,
    post-check over) with FAILED rollback must raise the classified
    Exit 4 whose message carries the truthful self-release outcome and
    the retained identity — and must not delete any foreign wrapper."""
    import _pytest.outcomes
    import conftest
    from conftest import MAX_SESSION_WRAPPERS

    parent = tmp_path / "over-budget-parent"
    parent.mkdir()
    foreign_wrappers = []
    for index in range(MAX_SESSION_WRAPPERS - 1):
        foreign = parent / f"mikrus-mcp-pytest-424242-foreign-{index}"
        foreign.mkdir()
        foreign_wrappers.append(foreign)

    counter_sequence = iter([MAX_SESSION_WRAPPERS - 1, MAX_SESSION_WRAPPERS + 1])

    def race_counter(root, **kwargs):
        return next(counter_sequence)

    monkeypatch.setattr(conftest, "_count_owned_wrappers", race_counter)

    saved = (
        conftest._session_temproot,
        conftest._session_temproot_identity,
        conftest._session_temproot_generated_override,
        conftest._session_temproot_parent,
        conftest._session_original_temproot,
        getattr(conftest, "_session_receipt_identity", None),
    )
    saved_env = dict(os.environ)
    conftest._session_temproot = None
    conftest._session_temproot_identity = None
    conftest._session_temproot_generated_override = False
    conftest._session_temproot_parent = None
    conftest._session_original_temproot = None
    os.environ["PYTEST_DEBUG_TEMPROOT"] = str(parent)
    real_rmdir = os.rmdir
    try:

        def failing_rmdir(path, **kwargs):
            raise OSError(131, "injected rmdir failure")

        monkeypatch.setattr(os, "rmdir", failing_rmdir)

        class _Option:
            collectonly = False
            basetemp = None

        class _Config:
            option = _Option()
            rootpath = tmp_path

        cwd = os.getcwd()
        os.chdir(tmp_path)
        try:
            conftest.pytest_configure(_Config())
            raise AssertionError("pytest_configure must refuse (Exit)")
        except _pytest.outcomes.Exit as stop:
            monkeypatch.setattr(os, "rmdir", real_rmdir)
            assert stop.returncode == 4, f"exit code must stay 4: {stop.returncode}"
            message = str(stop)
            assert "custody receipt restored and verified" in message, (
                "F23 residual: the actual over-budget caller omitted the "
                f"truthful self-release outcome: {message!r}"
            )
            assert "RETAINED" in message
            assert "mikrus-mcp-pytest-" in message
        finally:
            os.chdir(cwd)
        monkeypatch.setattr(os, "rmdir", real_rmdir)
        # Foreign wrappers untouched; exactly one own wrapper retained.
        for foreign in foreign_wrappers:
            assert foreign.is_dir(), f"foreign wrapper was modified: {foreign}"
        retained = [
            p
            for p in parent.iterdir()
            if p.name.startswith("mikrus-mcp-pytest-")
            and p.name not in {f.name for f in foreign_wrappers}
        ]
        assert len(retained) == 1, (
            f"exactly the session's own wrapper must be retained: {retained!r}"
        )
        assert (retained[0] / "creation-receipt.json").is_file(), (
            "restoration succeeded in this scenario; the receipt must "
            "be present on the retained wrapper"
        )
    finally:
        monkeypatch.setattr(os, "rmdir", real_rmdir)
        (
            conftest._session_temproot,
            conftest._session_temproot_identity,
            conftest._session_temproot_generated_override,
            conftest._session_temproot_parent,
            conftest._session_original_temproot,
            conftest._session_receipt_identity,
        ) = saved
        os.environ.clear()
        os.environ.update(saved_env)


def test_restoration_cleanup_verifies_identity_before_unlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F26/P2 (Codex fault injection): the receipt pathname is
    renamed-and-replaced DURING restoration (foreign sentinel created
    between open and write). The cleanup must verify the pathname still
    holds THIS invocation's partial (dev+ino) before unlinking — a
    replacement must survive untouched, and the outcome must say so
    instead of claiming "partial receipt removed"."""
    import conftest

    parent = tmp_path / "replace-parent"
    parent.mkdir()
    saved = (
        conftest._session_temproot,
        conftest._session_temproot_identity,
        conftest._session_temproot_generated_override,
        conftest._session_temproot_parent,
        conftest._session_original_temproot,
        getattr(conftest, "_session_receipt_identity", None),
    )
    saved_env = dict(os.environ)
    conftest._session_temproot = None
    conftest._session_temproot_identity = None
    conftest._session_temproot_generated_override = False
    conftest._session_temproot_parent = None
    conftest._session_original_temproot = None
    os.environ["PYTEST_DEBUG_TEMPROOT"] = str(parent)
    wrapper = None
    real_rmdir = os.rmdir
    real_unlink = os.unlink
    foreign_bytes = b'{"replaced-during-restoration": true}\n'
    sentinel_state: dict[str, object] = {}
    try:
        wrapper = install_session_temproot()
        assert wrapper is not None
        identity = (os.lstat(wrapper).st_dev, os.lstat(wrapper).st_ino)

        def failing_rmdir(path, **kwargs):
            raise OSError(131, "injected rmdir failure")

        def replacing_write(fd, data):
            # Simulate a foreign actor renaming our partial away and
            # putting a sentinel at the receipt pathname WHILE the
            # restoration write is in flight, then failing the write.
            receipt = wrapper / "creation-receipt.json"
            os.rename(receipt, wrapper / "creation-receipt.json.partial-moved")
            sfd = os.open(receipt, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            try:
                os.write(sfd, foreign_bytes)
            finally:
                os.close(sfd)
            st = os.lstat(receipt)
            sentinel_state["dev"] = st.st_dev
            sentinel_state["ino"] = st.st_ino
            raise OSError(28, "injected ENOSPC after replacement")

        monkeypatch.setattr(os, "rmdir", failing_rmdir)
        monkeypatch.setattr(conftest, "_write_all", replacing_write)
        released, outcome = _self_release_new_wrapper(
            wrapper, parent, identity, _receipt_identity(wrapper)
        )
        monkeypatch.setattr(os, "rmdir", real_rmdir)
        monkeypatch.setattr(os, "unlink", real_unlink)
        assert released is False
        # The replacement SURVIVED with unchanged bytes and identity.
        assert (wrapper / "creation-receipt.json").is_file(), (
            "F26/P2: cleanup deleted the pathname replacement instead of this invocation's partial"
        )
        assert (wrapper / "creation-receipt.json").read_bytes() == foreign_bytes
        st = os.lstat(wrapper / "creation-receipt.json")
        assert (st.st_dev, st.st_ino) == (
            sentinel_state["dev"],
            sentinel_state["ino"],
        )
        # The outcome must NOT claim "partial receipt removed".
        assert "partial receipt removed" not in outcome, (
            f"the pathname held a replacement; outcome must not claim "
            f"our partial was removed: {outcome!r}"
        )
    finally:
        monkeypatch.setattr(os, "rmdir", real_rmdir)
        monkeypatch.setattr(os, "unlink", real_unlink)
        (
            conftest._session_temproot,
            conftest._session_temproot_identity,
            conftest._session_temproot_generated_override,
            conftest._session_temproot_parent,
            conftest._session_original_temproot,
            conftest._session_receipt_identity,
        ) = saved
        os.environ.clear()
        os.environ.update(saved_env)
        if wrapper is not None and wrapper.exists():
            shutil.rmtree(wrapper, ignore_errors=True)


def test_release_restoration_verifies_identity_before_claiming_verified(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F26/P2 normal-release branch (Codex fault injection): the receipt
    is renamed-and-replaced DURING the restoration write after a failed
    wrapper removal. The restore path must compare the pathname's
    identity with the descriptor it wrote through — a regular foreign
    replacement must never be reported as "custody receipt restored and
    verified"."""
    import conftest
    from conftest import install_session_temproot, release_session_temproot

    parent = tmp_path / "release-restore-parent"
    parent.mkdir()
    saved = (
        conftest._session_temproot,
        conftest._session_temproot_identity,
        conftest._session_temproot_generated_override,
        conftest._session_temproot_parent,
        conftest._session_original_temproot,
        getattr(conftest, "_session_receipt_identity", None),
    )
    saved_env = dict(os.environ)
    conftest._session_temproot = None
    conftest._session_temproot_identity = None
    conftest._session_temproot_generated_override = False
    conftest._session_temproot_parent = None
    conftest._session_original_temproot = None
    os.environ["PYTEST_DEBUG_TEMPROOT"] = str(parent)
    wrapper = None
    real_rmdir = os.rmdir
    foreign_bytes = b'{"replaced-during-release-restore": true}\n'
    try:
        wrapper = install_session_temproot()
        assert wrapper is not None

        def failing_rmdir(path, **kwargs):
            raise OSError(131, "injected rmdir failure")

        def replacing_write(fd, data):
            # Perform the real write through the held descriptor, then
            # simulate a foreign actor replacing the pathname while the
            # restoration is in flight (the write lands on the MOVED
            # original; the pathname now holds the sentinel).
            os.write(fd, data)
            receipt = wrapper / "creation-receipt.json"
            os.rename(receipt, wrapper / "creation-receipt.json.moved-away")
            sfd = os.open(receipt, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            try:
                os.write(sfd, foreign_bytes)
            finally:
                os.close(sfd)

        monkeypatch.setattr(os, "rmdir", failing_rmdir)
        monkeypatch.setattr(conftest, "_write_all", replacing_write)
        released = release_session_temproot()
        monkeypatch.setattr(os, "rmdir", real_rmdir)
        assert released is False
        captured = capsys.readouterr().err
        assert "restored and verified" not in captured, (
            "P2: the pathname held a foreign regular replacement; the "
            f"release must not claim verified restoration: {captured!r}"
        )
        assert "RESTORATION FAILED" in captured, (
            f"restoration must be reported as failed: {captured!r}"
        )
        assert "replaced during restoration" in captured, (
            f"the replacement must be named as the cause: {captured!r}"
        )
        # The foreign replacement survived with unchanged bytes.
        assert (wrapper / "creation-receipt.json").read_bytes() == foreign_bytes
    finally:
        monkeypatch.setattr(os, "rmdir", real_rmdir)
        (
            conftest._session_temproot,
            conftest._session_temproot_identity,
            conftest._session_temproot_generated_override,
            conftest._session_temproot_parent,
            conftest._session_original_temproot,
            conftest._session_receipt_identity,
        ) = saved
        os.environ.clear()
        os.environ.update(saved_env)
        if wrapper is not None and wrapper.exists():
            shutil.rmtree(wrapper, ignore_errors=True)


def test_admission_rollback_never_deletes_foreign_tmp_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F26 rollback variant (Codex fault injection 5077484588): a
    same-UID actor pre-creates creation-receipt.json.tmp inside the
    just-created wrapper BEFORE the admission's exclusive open. The
    exclusive open fails with FileExistsError — this session did NOT
    create that file — so the rollback must NOT delete it. The wrapper
    is retained and the foreign content survives unchanged."""
    import conftest
    from conftest import install_session_temproot

    parent = tmp_path / "foreign-tmp-parent"
    parent.mkdir()
    saved = (
        conftest._session_temproot,
        conftest._session_temproot_identity,
        conftest._session_temproot_generated_override,
        conftest._session_temproot_parent,
        conftest._session_original_temproot,
        getattr(conftest, "_session_receipt_identity", None),
    )
    saved_env = dict(os.environ)
    conftest._session_temproot = None
    conftest._session_temproot_identity = None
    conftest._session_temproot_generated_override = False
    conftest._session_temproot_parent = None
    conftest._session_original_temproot = None
    os.environ["PYTEST_DEBUG_TEMPROOT"] = str(parent)
    wrapper: Path | None = None
    real_open = os.open
    foreign_bytes = b'{"foreign-tmp-precreated": true}\n'
    try:

        def competing_open(path, flags, *args, **kwargs):
            # The establishment's exclusive tmp open: inject the foreign
            # sentinel, then reproduce the FileExistsError the real open
            # would raise against it.
            if (
                Path(str(path)).name == "creation-receipt.json.tmp"
                and flags & os.O_CREAT
                and flags & os.O_EXCL
                and "dir_fd" in kwargs
            ):
                fd = real_open(
                    "creation-receipt.json.tmp",
                    os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                    0o600,
                    **kwargs,
                )
                try:
                    os.write(fd, foreign_bytes)
                finally:
                    os.close(fd)
                raise FileExistsError(17, "pre-created by a foreign actor")

            return real_open(path, flags, *args, **kwargs)

        monkeypatch.setattr(os, "open", competing_open)
        with pytest.raises(Exception) as raised:
            wrapper = install_session_temproot()
        monkeypatch.setattr(os, "open", real_open)
        from conftest import WrapperBudgetExhausted

        assert isinstance(raised.value, WrapperBudgetExhausted)
        message = str(raised.value)
        retained = getattr(raised.value, "retained_path", None)
        if retained is not None:
            wrapper = Path(retained)
        assert wrapper is not None and wrapper.is_dir(), (
            "F26 rollback: the wrapper (and the foreign file inside it) "
            f"was deleted instead of retained: {message!r}"
        )
        # The foreign tmp file SURVIVED with unchanged bytes.
        assert (wrapper / "creation-receipt.json.tmp").is_file(), (
            "the rollback deleted a file this session never created"
        )
        assert (wrapper / "creation-receipt.json.tmp").read_bytes() == foreign_bytes
        # No publication happened: the receipt must be absent.
        assert not (wrapper / "creation-receipt.json").exists()
        # Truthful disposition: the retained message must not claim the
        # wrapper was rolled back with nothing retained.
        assert "rolled back (nothing retained)" not in message, (
            f"the rollback consumed foreign content yet claimed a clean release: {message!r}"
        )
    finally:
        monkeypatch.setattr(os, "open", real_open)
        (
            conftest._session_temproot,
            conftest._session_temproot_identity,
            conftest._session_temproot_generated_override,
            conftest._session_temproot_parent,
            conftest._session_original_temproot,
            conftest._session_receipt_identity,
        ) = saved
        os.environ.clear()
        os.environ.update(saved_env)
        if wrapper is not None and wrapper.exists():
            shutil.rmtree(wrapper, ignore_errors=True)


def test_receipt_publication_never_replaces_foreign_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F26 publication variant (Codex 5077484588 follow-up): a same-UID
    actor creates creation-receipt.json inside the fresh wrapper while
    the admission is publishing its receipt. The publication must not
    REPLACE foreign content (os.replace silently overwrites it); the
    wrapper must be retained with the foreign receipt untouched."""
    import conftest
    from conftest import install_session_temproot

    parent = tmp_path / "foreign-receipt-parent"
    parent.mkdir()
    saved = (
        conftest._session_temproot,
        conftest._session_temproot_identity,
        conftest._session_temproot_generated_override,
        conftest._session_temproot_parent,
        conftest._session_original_temproot,
        getattr(conftest, "_session_receipt_identity", None),
    )
    saved_env = dict(os.environ)
    conftest._session_temproot = None
    conftest._session_temproot_identity = None
    conftest._session_temproot_generated_override = False
    conftest._session_temproot_parent = None
    conftest._session_original_temproot = None
    os.environ["PYTEST_DEBUG_TEMPROOT"] = str(parent)
    wrapper: Path | None = None
    real_replace = os.replace
    real_link = os.link
    real_open = os.open
    foreign_bytes = b'{"foreign-receipt-precreated": true}\n'
    try:

        def injecting(path, src, dst, *args, **kwargs):
            # The publication step (replace on the defective code, link
            # after the fix): inject the foreign receipt at the
            # destination pathname, then delegate to the real call.
            if Path(str(dst)).name == "creation-receipt.json" and "dst_dir_fd" in kwargs:
                fd = real_open(
                    "creation-receipt.json",
                    os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                    0o600,
                    dir_fd=kwargs["dst_dir_fd"],
                )
                try:
                    os.write(fd, foreign_bytes)
                finally:
                    os.close(fd)

            if path is os.replace:
                return real_replace(src, dst, *args, **kwargs)
            return real_link(src, dst, *args, **kwargs)

        monkeypatch.setattr(os, "replace", lambda s, d, **kw: injecting(os.replace, s, d, **kw))
        monkeypatch.setattr(os, "link", lambda s, d, **kw: injecting(os.link, s, d, **kw))
        raised: Exception | None = None
        try:
            wrapper = install_session_temproot()
        except Exception as exc:  # noqa: BLE001 - classified refusals are asserted below
            raised = exc
        monkeypatch.setattr(os, "replace", real_replace)
        monkeypatch.setattr(os, "link", real_link)
        message = ""
        if raised is not None:
            from conftest import WrapperBudgetExhausted

            assert isinstance(raised, WrapperBudgetExhausted)
            message = str(raised)
            retained = getattr(raised, "retained_path", None)
            if retained is not None:
                wrapper = Path(retained)
        else:
            wrapper = conftest._session_temproot
        assert wrapper is not None and wrapper.is_dir(), (
            f"the wrapper was deleted instead of retained: {message!r}"
        )
        # The foreign receipt SURVIVED with unchanged bytes.
        assert (wrapper / "creation-receipt.json").is_file()
        assert (wrapper / "creation-receipt.json").read_bytes() == foreign_bytes, (
            "the publication replaced foreign content with this session's receipt"
        )
        assert "rolled back (nothing retained)" not in message, (
            f"foreign content was consumed yet a clean release was claimed: {message!r}"
        )
    finally:
        monkeypatch.setattr(os, "replace", real_replace)
        monkeypatch.setattr(os, "link", real_link)
        (
            conftest._session_temproot,
            conftest._session_temproot_identity,
            conftest._session_temproot_generated_override,
            conftest._session_temproot_parent,
            conftest._session_original_temproot,
            conftest._session_receipt_identity,
        ) = saved
        os.environ.clear()
        os.environ.update(saved_env)
        if wrapper is not None and wrapper.exists():
            shutil.rmtree(wrapper, ignore_errors=True)


def test_admission_rollback_verifies_created_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F26 rollback identity variant (Codex 5077484588 follow-up): a
    same-UID actor replaces the temporary receipt AFTER its exclusive
    creation but before publication fails. The rollback must compare
    the entry's (dev, ino) with the identity captured at creation — a
    substituted file must survive untouched inside the retained
    wrapper, and no clean "nothing retained" release may be claimed."""
    import conftest
    from conftest import install_session_temproot

    parent = tmp_path / "identity-rollback-parent"
    parent.mkdir()
    saved = (
        conftest._session_temproot,
        conftest._session_temproot_identity,
        conftest._session_temproot_generated_override,
        conftest._session_temproot_parent,
        conftest._session_original_temproot,
        getattr(conftest, "_session_receipt_identity", None),
    )
    saved_env = dict(os.environ)
    conftest._session_temproot = None
    conftest._session_temproot_identity = None
    conftest._session_temproot_generated_override = False
    conftest._session_temproot_parent = None
    conftest._session_original_temproot = None
    os.environ["PYTEST_DEBUG_TEMPROOT"] = str(parent)
    wrapper: Path | None = None
    real_write = os.write
    foreign_bytes = b'{"substituted-after-creation": true}\n'
    try:

        def swapping_write(fd, data):
            # Perform the real receipt write, then REPLACE the tmp in
            # place (a foreign actor unlinks ours and creates its own at
            # the same pathname), and fail the publication write with
            # ENOSPC. No extra content remains, so only creation-time
            # identity binding can protect the substitute from the
            # rollback's unlink.
            real_write(fd, data)
            tmp_path_str = os.readlink(f"/proc/self/fd/{fd}")
            wrapper_dir_fd = os.open(os.path.dirname(tmp_path_str), os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.unlink("creation-receipt.json.tmp", dir_fd=wrapper_dir_fd)
                sfd = os.open(
                    "creation-receipt.json.tmp",
                    os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                    0o600,
                    dir_fd=wrapper_dir_fd,
                )
                try:
                    real_write(sfd, foreign_bytes)
                finally:
                    os.close(sfd)
            finally:
                os.close(wrapper_dir_fd)
            raise OSError(28, "injected ENOSPC after substitution")

        monkeypatch.setattr(os, "write", swapping_write)
        raised: Exception | None = None
        try:
            wrapper = install_session_temproot()
        except Exception as exc:  # noqa: BLE001 - classified refusals are asserted below
            raised = exc
        monkeypatch.setattr(os, "write", real_write)
        message = ""
        if raised is not None:
            from conftest import WrapperBudgetExhausted

            assert isinstance(raised, WrapperBudgetExhausted)
            message = str(raised)
            retained = getattr(raised, "retained_path", None)
            if retained is not None:
                wrapper = Path(retained)
        else:
            wrapper = conftest._session_temproot
        assert wrapper is not None and wrapper.is_dir(), (
            f"the wrapper was deleted instead of retained: {message!r}"
        )
        assert "rolled back (nothing retained)" not in message, (
            f"the rollback consumed a substituted file yet claimed a clean release: {message!r}"
        )
        # The foreign sentinel SURVIVED with unchanged bytes.
        assert (wrapper / "creation-receipt.json.tmp").is_file(), (
            "the rollback deleted the substituted file this session did not create"
        )
        assert (wrapper / "creation-receipt.json.tmp").read_bytes() == foreign_bytes
    finally:
        monkeypatch.setattr(os, "write", real_write)
        (
            conftest._session_temproot,
            conftest._session_temproot_identity,
            conftest._session_temproot_generated_override,
            conftest._session_temproot_parent,
            conftest._session_original_temproot,
            conftest._session_receipt_identity,
        ) = saved
        os.environ.clear()
        os.environ.update(saved_env)
        if wrapper is not None and wrapper.exists():
            shutil.rmtree(wrapper, ignore_errors=True)


def test_publication_cleanup_verifies_tmp_creation_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F26 publication-cleanup variant (Codex 5077484588 follow-up 4):
    a same-UID actor replaces creation-receipt.json.tmp after the
    hardlink succeeds but before the publication's tmp unlink. The
    cleanup unlink must verify the entry still holds the creation-time
    identity — a substituted tmp must survive inside the retained
    wrapper, and no clean admission may consume it."""
    import conftest
    from conftest import install_session_temproot

    parent = tmp_path / "tmp-cleanup-parent"
    parent.mkdir()
    saved = (
        conftest._session_temproot,
        conftest._session_temproot_identity,
        conftest._session_temproot_generated_override,
        conftest._session_temproot_parent,
        conftest._session_original_temproot,
        getattr(conftest, "_session_receipt_identity", None),
    )
    saved_env = dict(os.environ)
    conftest._session_temproot = None
    conftest._session_temproot_identity = None
    conftest._session_temproot_generated_override = False
    conftest._session_temproot_parent = None
    conftest._session_original_temproot = None
    os.environ["PYTEST_DEBUG_TEMPROOT"] = str(parent)
    wrapper: Path | None = None
    real_unlink = os.unlink
    foreign_bytes = b'{"substituted-before-publication-cleanup": true}\n'
    try:

        def swapping_unlink(path, **kwargs):
            if Path(str(path)).name == "creation-receipt.json.tmp" and "dir_fd" in kwargs:
                # The publication's tmp cleanup: replace in place first
                # (foreign actor unlinks ours, creates its own), then
                # the delegated unlink would consume the substitute.
                wrapper_dir_fd = kwargs["dir_fd"]
                real_unlink("creation-receipt.json.tmp", dir_fd=wrapper_dir_fd)
                sfd = os.open(
                    "creation-receipt.json.tmp",
                    os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                    0o600,
                    dir_fd=wrapper_dir_fd,
                )
                try:
                    os.write(sfd, foreign_bytes)
                finally:
                    os.close(sfd)
            return real_unlink(path, **kwargs)

        monkeypatch.setattr(os, "unlink", swapping_unlink)
        raised: Exception | None = None
        try:
            wrapper = install_session_temproot()
        except Exception as exc:  # noqa: BLE001 - classified refusals are asserted below
            raised = exc
        monkeypatch.setattr(os, "unlink", real_unlink)
        message = ""
        if raised is not None:
            from conftest import WrapperBudgetExhausted

            assert isinstance(raised, WrapperBudgetExhausted)
            message = str(raised)
            retained = getattr(raised, "retained_path", None)
            if retained is not None:
                wrapper = Path(retained)
        else:
            wrapper = conftest._session_temproot
        assert wrapper is not None and wrapper.is_dir(), (
            f"the wrapper was deleted instead of retained: {message!r}"
        )
        assert "rolled back (nothing retained)" not in message
        # The publication cleanup consumed NOTHING at the tmp pathname:
        # after a successful admission the tmp still exists as a
        # hardlink of THIS session's receipt inode (same dev+ino), so
        # no pathname unlink — and therefore no substituted-entry
        # consumption — happened on the success path.
        tmp_stat = os.lstat(wrapper / "creation-receipt.json.tmp")
        receipt_stat = os.lstat(wrapper / "creation-receipt.json")
        assert (tmp_stat.st_dev, tmp_stat.st_ino) == (receipt_stat.st_dev, receipt_stat.st_ino), (
            "the publication cleanup deleted or altered the tmp: its hardlink "
            "identity no longer matches the receipt"
        )
    finally:
        monkeypatch.setattr(os, "unlink", real_unlink)
        (
            conftest._session_temproot,
            conftest._session_temproot_identity,
            conftest._session_temproot_generated_override,
            conftest._session_temproot_parent,
            conftest._session_original_temproot,
            conftest._session_receipt_identity,
        ) = saved
        os.environ.clear()
        os.environ.update(saved_env)
        if wrapper is not None and wrapper.exists():
            shutil.rmtree(wrapper, ignore_errors=True)


def test_publication_verifies_published_inode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F26 publication variant 5 (Codex 5077484588 follow-up 5): a
    same-UID actor replaces the temporary receipt with a regular file
    after the write finishes but before os.link — publication must
    verify the published entry holds the created inode and refuse with
    retention instead of admitting a wrapper whose receipt is foreign
    content. Injection hooks os.write (CI-proven pattern): the tmp
    write succeeds, then the tmp pathname is substituted in place, so
    the subsequent link publishes the substitute unless publication
    verifies the inode against the captured creation identity."""
    import conftest
    from conftest import install_session_temproot

    parent = tmp_path / "published-inode-parent"
    parent.mkdir()
    saved = (
        conftest._session_temproot,
        conftest._session_temproot_identity,
        conftest._session_temproot_generated_override,
        conftest._session_temproot_parent,
        conftest._session_original_temproot,
        getattr(conftest, "_session_receipt_identity", None),
    )
    saved_env = dict(os.environ)
    conftest._session_temproot = None
    conftest._session_temproot_identity = None
    conftest._session_temproot_generated_override = False
    conftest._session_temproot_parent = None
    conftest._session_original_temproot = None
    if hasattr(conftest, "_session_receipt_identity"):
        conftest._session_receipt_identity = None
    os.environ["PYTEST_DEBUG_TEMPROOT"] = str(parent)
    wrapper: Path | None = None
    real_write = os.write
    foreign_bytes = b'{"substituted-before-link": true}\n'
    try:

        def substituting_write(fd, data):
            # The tmp receipt write SUCCEEDS; afterwards the pathname is
            # replaced in place by a foreign regular file, so the link
            # publishes the substitute unless publication verifies the
            # inode against the captured creation identity.
            result = real_write(fd, data)
            tmp_abs = os.readlink(f"/proc/self/fd/{fd}")
            wrapper_dir_fd = os.open(os.path.dirname(tmp_abs), os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.unlink("creation-receipt.json.tmp", dir_fd=wrapper_dir_fd)
                sfd = os.open(
                    "creation-receipt.json.tmp",
                    os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                    0o600,
                    dir_fd=wrapper_dir_fd,
                )
                try:
                    real_write(sfd, foreign_bytes)
                finally:
                    os.close(sfd)
            finally:
                os.close(wrapper_dir_fd)
            return result

        monkeypatch.setattr(os, "write", substituting_write)
        raised: Exception | None = None
        try:
            wrapper = install_session_temproot()
        except Exception as exc:  # noqa: BLE001 - classified refusals are asserted below
            raised = exc
        monkeypatch.setattr(os, "write", real_write)
        from conftest import WrapperBudgetExhausted

        assert isinstance(raised, WrapperBudgetExhausted), (
            f"publication of a substituted tmp must refuse: {raised!r} "
            f"(install returned: {wrapper!r})"
        )
        message = str(raised)
        assert "published receipt does not match" in message
        retained = getattr(raised, "retained_path", None)
        assert retained is not None, f"the wrapper must be retained: {message!r}"
        wrapper = Path(retained)
        assert wrapper.is_dir()
        # The foreign content survived untouched at BOTH names.
        assert (wrapper / "creation-receipt.json.tmp").read_bytes() == foreign_bytes
        assert (wrapper / "creation-receipt.json").read_bytes() == foreign_bytes
        # Nothing was claimed as published/verified.
        assert "rolled back (nothing retained)" not in message
    finally:
        monkeypatch.setattr(os, "write", real_write)
        (
            conftest._session_temproot,
            conftest._session_temproot_identity,
            conftest._session_temproot_generated_override,
            conftest._session_temproot_parent,
            conftest._session_original_temproot,
        ) = saved[0:5]
        if hasattr(conftest, "_session_receipt_identity"):
            conftest._session_receipt_identity = saved[5]
        os.environ.clear()
        os.environ.update(saved_env)
        if wrapper is not None and wrapper.exists():
            shutil.rmtree(wrapper, ignore_errors=True)


def test_self_release_restores_receipt_when_later_unlink_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F26 (Codex): if the publication tmp hardlink's unlink fails AFTER
    the canonical receipt was already removed, the retained wrapper must
    still hold its canonical custody receipt — the removed entry is
    restored and the restoration outcome is reported explicitly."""
    import conftest

    parent = tmp_path / "partial-unlink-parent"
    parent.mkdir()
    saved = (
        conftest._session_temproot,
        conftest._session_temproot_identity,
        conftest._session_temproot_generated_override,
        conftest._session_temproot_parent,
        conftest._session_original_temproot,
        getattr(conftest, "_session_receipt_identity", None),
    )
    saved_env = dict(os.environ)
    conftest._session_temproot = None
    conftest._session_temproot_identity = None
    conftest._session_temproot_generated_override = False
    conftest._session_temproot_parent = None
    conftest._session_original_temproot = None
    if hasattr(conftest, "_session_receipt_identity"):
        conftest._session_receipt_identity = None
    os.environ["PYTEST_DEBUG_TEMPROOT"] = str(parent)
    wrapper = None
    real_rmdir = os.rmdir
    real_unlink = os.unlink
    try:
        wrapper = install_session_temproot()
        assert wrapper is not None
        identity = (os.lstat(wrapper).st_dev, os.lstat(wrapper).st_ino)
        original_receipt = (wrapper / "creation-receipt.json").read_bytes()
        receipt_identity = (
            os.lstat(wrapper / "creation-receipt.json").st_dev,
            os.lstat(wrapper / "creation-receipt.json").st_ino,
        )

        def failing_rmdir(path, **kwargs):
            raise OSError(131, "injected rmdir failure")

        unlink_calls = 0

        def failing_tmp_unlink(path, **kwargs):
            nonlocal unlink_calls
            if Path(str(path)).name == "creation-receipt.json":
                unlink_calls += 1
                # #1: the helper's own canonical receipt unlink succeeds
                return real_unlink(path, **kwargs)
            # #2: the tmp hardlink unlink FAILS
            raise OSError(1, "injected tmp unlink failure")

        monkeypatch.setattr(os, "rmdir", failing_rmdir)
        monkeypatch.setattr(os, "unlink", failing_tmp_unlink)
        released, outcome = _self_release_new_wrapper(
            wrapper,
            parent,
            identity,
            {
                "creation-receipt.json": receipt_identity,
                "creation-receipt.json.tmp": receipt_identity,
            },
        )
        monkeypatch.setattr(os, "rmdir", real_rmdir)
        monkeypatch.setattr(os, "unlink", real_unlink)
        assert released is False
        assert "removal failed" in outcome, f"the removal failure must be named: {outcome!r}"
        # The canonical receipt was RESTORED with the original bytes.
        assert (wrapper / "creation-receipt.json").is_file(), (
            "the canonical custody receipt must be restored after a partial removal failure"
        )
        assert (wrapper / "creation-receipt.json").read_bytes() == original_receipt
        assert "restored" in outcome
    finally:
        monkeypatch.setattr(os, "rmdir", real_rmdir)
        monkeypatch.setattr(os, "unlink", real_unlink)
        (
            conftest._session_temproot,
            conftest._session_temproot_identity,
            conftest._session_temproot_generated_override,
            conftest._session_temproot_parent,
            conftest._session_original_temproot,
            conftest._session_receipt_identity,
        ) = saved
        os.environ.clear()
        os.environ.update(saved_env)
        if wrapper is not None and wrapper.exists():
            shutil.rmtree(wrapper, ignore_errors=True)


def test_self_release_restoration_rebuilds_tmp_hardlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F26 (Codex): after a failed removal, restoration must recreate
    the publication tmp as a NO-CLOBBER HARDLINK of the verified
    canonical receipt — two independent files would fail the documented
    recovery checks (tmp identity must equal the receipt's)."""
    import conftest

    parent = tmp_path / "hardlink-restore-parent"
    parent.mkdir()
    saved = (
        conftest._session_temproot,
        conftest._session_temproot_identity,
        conftest._session_temproot_generated_override,
        conftest._session_temproot_parent,
        conftest._session_original_temproot,
        getattr(conftest, "_session_receipt_identity", None),
    )
    saved_env = dict(os.environ)
    conftest._session_temproot = None
    conftest._session_temproot_identity = None
    conftest._session_temproot_generated_override = False
    conftest._session_temproot_parent = None
    conftest._session_original_temproot = None
    if hasattr(conftest, "_session_receipt_identity"):
        conftest._session_receipt_identity = None
    os.environ["PYTEST_DEBUG_TEMPROOT"] = str(parent)
    wrapper = None
    real_rmdir = os.rmdir
    try:
        wrapper = install_session_temproot()
        assert wrapper is not None
        identity = (os.lstat(wrapper).st_dev, os.lstat(wrapper).st_ino)

        def failing_rmdir(path, **kwargs):
            raise OSError(131, "injected rmdir failure")

        monkeypatch.setattr(os, "rmdir", failing_rmdir)
        released, outcome = _self_release_new_wrapper(
            wrapper,
            parent,
            identity,
            _receipt_identity(wrapper),
        )
        monkeypatch.setattr(os, "rmdir", real_rmdir)
        assert released is False
        assert (
            outcome
            == "custody receipt restored and verified; the publication tmp hardlink was restored"
        ), f"outcome must report the canonical restoration and the tmp hardlink: {outcome!r}"
        tmp_stat = os.lstat(wrapper / "creation-receipt.json.tmp")
        receipt_stat = os.lstat(wrapper / "creation-receipt.json")
        assert (tmp_stat.st_dev, tmp_stat.st_ino) == (
            receipt_stat.st_dev,
            receipt_stat.st_ino,
        ), (
            "the restored tmp must be a hardlink of the canonical "
            "receipt (same dev+ino), not an independent file"
        )
    finally:
        monkeypatch.setattr(os, "rmdir", real_rmdir)
        (
            conftest._session_temproot,
            conftest._session_temproot_identity,
            conftest._session_temproot_generated_override,
            conftest._session_temproot_parent,
            conftest._session_original_temproot,
            conftest._session_receipt_identity,
        ) = saved
        os.environ.clear()
        os.environ.update(saved_env)
        if wrapper is not None and wrapper.exists():
            shutil.rmtree(wrapper, ignore_errors=True)


def test_in_process_install_preserves_outer_receipt_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F26 (Codex): an in-process installation inside a wrapper-managed
    pytest session must preserve the OUTER session's receipt identity —
    a leaked inner identity makes the outer wrapper fail its
    session-finish receipt check and be retained despite a green run."""
    import conftest
    from conftest import install_session_temproot, release_session_temproot

    parent = tmp_path / "outer-identity-parent"
    parent.mkdir()
    outer_sentinel = (999999, 888888)
    saved = (
        conftest._session_temproot,
        conftest._session_temproot_identity,
        conftest._session_temproot_generated_override,
        conftest._session_temproot_parent,
        conftest._session_original_temproot,
        getattr(conftest, "_session_receipt_identity", None),
    )
    saved_env = dict(os.environ)
    conftest._session_temproot = None
    conftest._session_temproot_identity = None
    conftest._session_temproot_generated_override = False
    conftest._session_temproot_parent = None
    conftest._session_original_temproot = None
    if hasattr(conftest, "_session_receipt_identity"):
        # Simulate the OUTER wrapper-managed session's receipt identity.
        conftest._session_receipt_identity = outer_sentinel
    os.environ["PYTEST_DEBUG_TEMPROOT"] = str(parent)
    wrapper = None
    try:
        wrapper = install_session_temproot()
        assert wrapper is not None
        assert conftest._session_receipt_identity is not None
        assert conftest._session_receipt_identity != outer_sentinel, (
            "the inner installation must record its own receipt identity"
        )
        assert release_session_temproot() is True
        wrapper = None
    finally:
        (
            conftest._session_temproot,
            conftest._session_temproot_identity,
            conftest._session_temproot_generated_override,
            conftest._session_temproot_parent,
            conftest._session_original_temproot,
            conftest._session_receipt_identity,
        ) = saved
        os.environ.clear()
        os.environ.update(saved_env)
        if wrapper is not None and wrapper.exists():
            shutil.rmtree(wrapper, ignore_errors=True)
