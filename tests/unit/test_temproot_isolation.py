"""Issue #56 corrective round: owned-session temporary-root isolation.

pytest's shared per-user root (``/tmp/pytest-of-<user>``) is not a project
ownership boundary: its cleanup classifies directories only by prefix,
numbering and lock expiry, so a green mikrus-mcp session could prune
directories created by any other same-UID consumer. Every session now runs
inside a repo-namespaced wrapper root (``mikrus-mcp-pytest-<pid>-<epoch>``)
that the session itself creates and removes at finish.

These tests exercise the real lifecycle in subprocess sessions - green,
failing, SIGINT, SIGTERM and SIGKILL - and assert the ownership contract:
foreign resources are never mutated, retained residue stays confined to
owned wrappers, unknown-owned content and symlink substitution fail closed.

The outer session itself owns a wrapper (created by its own
``pytest_configure``), so every wrapper assertion is delta-based against a
before-snapshot, and tests that touch the module globals save and restore
the outer session's recorded ownership.
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest
from conftest import (
    SESSION_TEMPROOT_PREFIX,
    install_session_temproot,
    release_session_temproot,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
REPO_TESTS = Path(__file__).resolve().parents[1]
_WRAPPER_BASE = Path(tempfile.gettempdir())


def _wrapper_roots() -> set[Path]:
    return set(_WRAPPER_BASE.glob(f"{SESSION_TEMPROOT_PREFIX}*"))


def _shared_numbered_root() -> Path:
    return _WRAPPER_BASE / "pytest-of-pablo"


@pytest.fixture
def clean_session_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Children must exercise the wrapper mechanism itself, so the outer
    session's temproot override is removed from their environment."""
    monkeypatch.delenv("PYTEST_DEBUG_TEMPROOT", raising=False)


def _write_live_probe(name: str, body: str) -> Path:
    """Write a throwaway probe test inside the repo tree so the repo
    conftest (and its wrapper mechanism) is loaded; caller unlinks it."""
    live_test = REPO_TESTS / "unit" / name
    live_test.write_text(body)
    return live_test


def _run_real_suite(live_test: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        [sys.executable, "-m", "pytest", "-q", str(live_test), "-p", "no:cacheprovider"],
        capture_output=True,
        text=True,
        timeout=300,
        cwd=str(REPO_ROOT),
        env=dict(os.environ),
    )


def _reap_orphaned_wrappers(before: set[Path]) -> None:
    """Reclaim owned wrappers this test itself caused to be orphaned (its
    own subprocesses are quiescent by the time this runs)."""
    for wrapper in _wrapper_roots() - before:
        shutil.rmtree(wrapper, ignore_errors=True)


# --- scenarios 7 + 11 + 1 + 2: green sessions -------------------------------


def test_green_session_removes_own_wrapper_and_never_touches_foreign_resources(
    tmp_path: Path, clean_session_env: None
) -> None:
    """A green session removes exactly its own wrapper (independent
    readback) and never touches the shared pytest-of-<user> root: a
    same-UID foreign numbered directory, foreign garbage and an unknown
    marker survive untouched."""
    shared = _shared_numbered_root()
    foreign_numbered = shared / "pytest-999999"
    foreign_garbage = shared / "garbage-foreign"
    marker = shared / "mikrus-foreign-marker.txt"
    foreign_numbered.mkdir(parents=True, exist_ok=True)
    (foreign_numbered / "foreign-debug.txt").write_text("diagnostics")
    foreign_garbage.mkdir(exist_ok=True)
    marker.write_text("must survive")

    before = _wrapper_roots()
    live_test = _write_live_probe(
        "test_iss56_green_probe.py",
        "def test_green(tmp_path):\n    assert not (tmp_path / 'x').exists()\n",
    )
    try:
        done = _run_real_suite(live_test)
        assert done.returncode == 0, done.stdout + done.stderr
        # Independent readback: no owned wrapper remains beyond the outer
        # session's own.
        assert _wrapper_roots() == before
    finally:
        live_test.unlink(missing_ok=True)
        _reap_orphaned_wrappers(before)

    # Foreign resources untouched.
    assert (foreign_numbered / "foreign-debug.txt").read_text() == "diagnostics"
    assert foreign_garbage.is_dir()
    assert marker.read_text() == "must survive"


def test_repeated_green_runs_do_not_accumulate(tmp_path: Path, clean_session_env: None) -> None:
    """Three consecutive green owned runs leave zero wrappers beyond the
    outer session's: retention cannot accumulate across owned runs."""
    before = _wrapper_roots()
    live_test = _write_live_probe("test_iss56_repeat_probe.py", "def test_ok():\n    assert True\n")
    try:
        for _ in range(3):
            done = _run_real_suite(live_test)
            assert done.returncode == 0, done.stdout + done.stderr
            assert _wrapper_roots() == before
    finally:
        live_test.unlink(missing_ok=True)
        _reap_orphaned_wrappers(before)


# --- scenario 8: assertion failure retains bounded owned evidence ----------


def test_failing_session_retains_bounded_owned_residue(
    tmp_path: Path, clean_session_env: None
) -> None:
    """A failing session keeps its numbered debug residue inside its own
    wrapper (explicit retained-evidence disposition), nothing escapes the
    wrapper, and owner-side recovery afterwards removes exactly that
    wrapper with an independent readback."""
    before = _wrapper_roots()
    live_test = _write_live_probe(
        "test_iss56_fail_probe.py",
        "def test_fail(tmp_path):\n    raise AssertionError('intentional')\n",
    )
    new_wrappers: set[Path] = set()
    try:
        done = _run_real_suite(live_test)
        assert done.returncode == 1
        new_wrappers = _wrapper_roots() - before
        assert len(new_wrappers) == 1, f"expected exactly one owned wrapper: {new_wrappers}"
        wrapper = next(iter(new_wrappers))
        assert list(wrapper.glob("pytest-of-*/pytest-*")), (
            "failing session must retain its numbered directory"
        )
    finally:
        live_test.unlink(missing_ok=True)

    # Owner-side recovery of the exactly identified, now-quiescent owned
    # wrapper, followed by an independent readback.
    for wrapper in new_wrappers:
        shutil.rmtree(wrapper)
    assert _wrapper_roots() == before
    _reap_orphaned_wrappers(before)


# --- scenarios 9 + 10: real interruption signals ---------------------------


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM, signal.SIGKILL])
def test_interrupted_session_confines_residue_to_owned_wrapper(
    tmp_path: Path, sig: signal.Signals, clean_session_env: None
) -> None:
    """SIGINT, SIGTERM and SIGKILL all leave the residue confined inside the
    owned wrapper (never in the shared root); owner-side external recovery
    afterwards reclaims exactly that wrapper with an independent readback."""
    before = _wrapper_roots()
    live_test = _write_live_probe(
        "test_iss56_sleep_probe.py",
        "import time\n"
        "def test_slow(tmp_path):\n"
        "    (tmp_path / 'started').write_text('1')\n"
        "    time.sleep(30)\n",
    )
    new_wrappers: set[Path] = set()
    process: subprocess.Popen[bytes] | None = None
    try:
        process = subprocess.Popen(  # noqa: S603
            [sys.executable, "-m", "pytest", "-q", str(live_test), "-p", "no:cacheprovider"],
            cwd=str(REPO_ROOT),
            env=dict(os.environ),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        # Wait for the owned wrapper, then for the probe test to actually
        # enter its body (marker written into the inner session's tmp).
        deadline = time.monotonic() + 60
        wrapper: Path | None = None
        while time.monotonic() < deadline:
            new = _wrapper_roots() - before
            if new:
                candidate = next(iter(new))
                if list(candidate.glob("pytest-of-*/pytest-*/test_slow0/started")):
                    wrapper = candidate
                    break
            time.sleep(0.2)
        assert wrapper is not None, "owned wrapper never appeared"
        process.send_signal(sig)
        process.wait(timeout=120)
        new_wrappers = _wrapper_roots() - before
    finally:
        if process is not None and process.poll() is None:
            process.kill()
            process.wait(timeout=30)
        live_test.unlink(missing_ok=True)

    assert process is not None and process.returncode != 0, (
        "interrupted session must not report success"
    )
    assert len(new_wrappers) == 1, f"residue must be confined to one owned wrapper: {new_wrappers}"
    wrapper = next(iter(new_wrappers))
    assert list(wrapper.glob("pytest-of-*/pytest-*")), "numbered residue retained in owned wrapper"
    # Nothing leaked into the shared per-user root.
    shared_now = _shared_numbered_root()
    if shared_now.exists():
        leaked = [p for p in shared_now.iterdir() if p.name.startswith(SESSION_TEMPROOT_PREFIX)]
        assert leaked == [], "owned session must never write into the shared per-user root"

    # Owner-side external recovery of the exactly identified owned wrapper.
    shutil.rmtree(wrapper)
    assert _wrapper_roots() - before == set()
    _reap_orphaned_wrappers(before)


# --- scenarios 3 + 4 + 5: release refuses foreign/unknown/symlink ----------


def _adopt_wrapper(base: Path) -> tuple[Path, tuple[Path | None, bool], dict[str, str]]:
    """Create an owned wrapper through the real mechanism. Returns the
    wrapper, the outer session's globals to restore afterwards, and a
    snapshot of the environment to restore."""
    import conftest

    saved_globals = (conftest._session_temproot, conftest._session_temproot_created)
    saved_env = dict(os.environ)
    os.environ.pop("PYTEST_DEBUG_TEMPROOT", None)
    conftest._session_temproot = None
    conftest._session_temproot_created = False
    wrapper = install_session_temproot()
    assert wrapper is not None and wrapper.exists()
    return wrapper, saved_globals, saved_env


def _restore_wrapper_globals(
    saved_globals: tuple[Path | None, bool], saved_env: dict[str, str], wrapper: Path
) -> None:
    import conftest

    conftest._session_temproot, conftest._session_temproot_created = saved_globals
    os.environ.clear()
    os.environ.update(saved_env)
    if wrapper.exists():  # orphaned by a refused/failed release: reclaim
        shutil.rmtree(wrapper, ignore_errors=True)


def test_release_refuses_active_foreign_wrapper(tmp_path: Path) -> None:
    """Scenario 3: a wrapper owned by a different session (not recorded as
    ours) is never removed - the release path only ever touches the exact
    path recorded at creation, even when that other wrapper looks stale
    (no lock, old timestamp)."""
    import conftest

    foreign = tmp_path / f"{SESSION_TEMPROOT_PREFIX}1-1"
    foreign.mkdir()
    (foreign / "pytest-of-pablo").mkdir()
    saved = (conftest._session_temproot, conftest._session_temproot_created)
    conftest._session_temproot = None
    conftest._session_temproot_created = False
    try:
        assert release_session_temproot() is False
        assert foreign.is_dir() and (foreign / "pytest-of-pablo").is_dir()
    finally:
        conftest._session_temproot, conftest._session_temproot_created = saved


def test_release_refuses_unknown_owned_content(tmp_path: Path) -> None:
    """Scenario 4: unrecognized content inside the wrapper (anything the
    session's pytest lifecycle could not have produced) fails the cleanup
    closed - nothing inside is mutated."""
    wrapper, saved_globals, saved_env = _adopt_wrapper(tmp_path)
    try:
        unknown = wrapper / "unknown-owned-dir"
        unknown.mkdir()
        (unknown / "data.txt").write_text("diagnostics")
        assert release_session_temproot() is False
        assert (unknown / "data.txt").read_text() == "diagnostics"
        assert wrapper.is_dir()
    finally:
        _restore_wrapper_globals(saved_globals, saved_env, wrapper)


def test_release_refuses_symlink_substitution(tmp_path: Path) -> None:
    """Scenario 5: a wrapper path replaced by a symlink (path substitution)
    fails the cleanup closed - the symlink is not followed and the target
    is untouched."""
    wrapper, saved_globals, saved_env = _adopt_wrapper(tmp_path)
    try:
        target = tmp_path / "substitution-target"
        target.mkdir()
        wrapper.rmdir()
        wrapper.symlink_to(target)
        assert target.is_dir()
        assert release_session_temproot() is False
        assert wrapper.is_symlink()
        assert target.is_dir()
    finally:
        _restore_wrapper_globals(saved_globals, saved_env, wrapper)


def test_release_refuses_retained_numbered_residue(tmp_path: Path) -> None:
    """A wrapper holding a numbered directory (retained debug evidence of a
    failing session) is not removed by the release path."""
    wrapper, saved_globals, saved_env = _adopt_wrapper(tmp_path)
    try:
        numbered = wrapper / "pytest-of-pablo" / "pytest-0"
        numbered.mkdir(parents=True)
        assert release_session_temproot() is False
        assert numbered.is_dir()
    finally:
        _restore_wrapper_globals(saved_globals, saved_env, wrapper)


def test_release_removes_own_wrapper_with_readback(tmp_path: Path) -> None:
    """Success path: an empty owned wrapper is removed and the removal is
    verified by an independent exists() readback."""
    wrapper, saved_globals, saved_env = _adopt_wrapper(tmp_path)
    try:
        assert release_session_temproot() is True
        assert not wrapper.exists()
    finally:
        _restore_wrapper_globals(saved_globals, saved_env, wrapper)
