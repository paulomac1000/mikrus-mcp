"""Issue #56 regressions: pinned tmp retention policy and inode admission.

The retention pin (``tmp_path_retention_policy = "failed"``) and the
session-start inode admission gate in ``tests/conftest.py`` exist because the
unit suite allocates ~170k filesystem entries per session and the pytest
default retention policy ("all", keep=3, 3-day lock window) multiplied that
into ~500k retained inodes on inode-constrained tmpfs. These tests fail if
either control is silently removed, disconnected from the pytest lifecycle,
or changed to the wrong filesystem/exit-code/threshold semantics.

Lifecycle tests run the real ``pytest_configure`` hook inside isolated
subprocess ``pytest.main`` sessions with injected ``statvfs`` observations —
deterministic fault injection; the shared host is never driven to real
ENOSPC.
"""

from __future__ import annotations

import os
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
    """A green session must remove its whole pytest-managed basetemp; a
    failing session keeps its numbered directory as bounded debug residue
    (tmp_path_retention_count default 3). The default "all" policy retains
    every session within a 3-day lock window, which multiplied this suite's
    ~170k-inode session footprint into ~500k retained inodes on tmpfs."""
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

class _Fake:
    def __init__(self, by_prefix, default):
        self.by_prefix = by_prefix
        self.default = default
    def __call__(self, path):
        for prefix, fields in self.by_prefix.items():
            if str(path).startswith(prefix):
                return os.statvfs_result(tuple(fields))
        return os.statvfs_result(tuple(self.default))

sys.path.insert(0, {tests_dir!r})
from conftest import pytest_configure  # noqa: E402

os.statvfs = _Fake({by_prefix!r}, {default!r})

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
    # pytest.main maps exit(returncode=4) to process exit 4; that mapping
    # is proven end-to-end by test_lifecycle_end_to_end_real_pytest_session.
    print("REFUSED", str(stop).split(":", 1)[0])
    sys.exit(4)
print("ADMITTED")
"""


def _run_gate_probe(
    *,
    collectonly: bool,
    basetemp: str | None,
    by_prefix: dict[str, os.statvfs_result],
    default: os.statvfs_result,
) -> subprocess.CompletedProcess[str]:
    driver = _DRIVER.format(
        tests_dir=str(REPO_TESTS),
        collectonly=collectonly,
        basetemp=basetemp,
        rootpath=str(REPO_ROOT),
        by_prefix={p: tuple(f) for p, f in by_prefix.items()},
        default=tuple(default),
    )
    env = dict(os.environ)
    # Keep the driver's real temporary directory discovery away from the
    # probe filesystems; the injected fakes decide admission.
    env["PYTEST_DEBUG_TEMPROOT"] = "/tmp"
    return subprocess.run(  # noqa: S603
        [sys.executable, "-c", driver],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
    )


def test_lifecycle_refusal_prevents_admission() -> None:
    """Full lifecycle: the real pytest_configure hook must refuse with exit
    code 4 when the effective filesystem (default temproot) is below the
    floor — the gate is wired into the pytest lifecycle, not a dead helper."""
    low = _statvfs(f_files=1_048_576, f_favail=MIN_FREE_INODES - 1)
    done = _run_gate_probe(
        collectonly=False,
        basetemp=None,
        by_prefix={},
        default=low,
    )
    assert done.returncode == 4
    assert "REFUSED ENVIRONMENT-ADMISSION" in done.stdout
    assert "ADMITTED" not in done.stdout


def test_lifecycle_admission_with_headroom() -> None:
    """A healthy filesystem must admit the session (no false refusal)."""
    ample = _statvfs(f_files=1_048_576, f_favail=MIN_FREE_INODES)
    done = _run_gate_probe(
        collectonly=False,
        basetemp=None,
        by_prefix={},
        default=ample,
    )
    assert done.returncode == 0
    assert done.stdout.strip().endswith("ADMITTED")


def test_lifecycle_collect_only_bypasses_admission() -> None:
    """Collection-only runs must bypass admission even below the floor."""
    low = _statvfs(f_files=1_048_576, f_favail=MIN_FREE_INODES - 1)
    done = _run_gate_probe(
        collectonly=True,
        basetemp=None,
        by_prefix={},
        default=low,
    )
    assert done.returncode == 0
    assert done.stdout.strip().endswith("ADMITTED")


def test_lifecycle_explicit_basetemp_takes_precedence(tmp_path: Path) -> None:
    """An explicit --basetemp must be probed instead of the default root:
    a healthy explicit destination must admit even when the default
    temproot is below the floor (no false refusal), and an exhausted
    explicit destination must refuse even when the default temproot is
    healthy (no false admission)."""
    exhausted = _statvfs(f_files=1_048_576, f_favail=1)
    ample = _statvfs(f_files=1_048_576, f_favail=1_000_000)
    # The destination lives under the repository tree (/home) so its path
    # prefix stays distinct from the default /tmp temproot probed by the
    # other scenario.
    destination = str(REPO_ROOT / "test-resource-probe-destination")

    healthy_destination = _run_gate_probe(
        collectonly=False,
        basetemp=destination,
        by_prefix={"/tmp": exhausted},  # default temproot exhausted
        default=ample,  # explicit destination healthy
    )
    assert healthy_destination.returncode == 0
    assert healthy_destination.stdout.strip().endswith("ADMITTED")

    exhausted_destination = _run_gate_probe(
        collectonly=False,
        basetemp=destination,
        by_prefix={str(REPO_ROOT): exhausted},  # explicit destination exhausted
        default=ample,  # default temproot healthy
    )
    assert exhausted_destination.returncode == 4
    assert "ADMITTED" not in exhausted_destination.stdout
    assert "REFUSED ENVIRONMENT-ADMISSION" in exhausted_destination.stdout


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
