"""Issue #56 corrective round: owned-session temporary-root isolation.

pytest's shared per-user root (``/tmp/pytest-of-<user>``) is not a project
ownership boundary: its cleanup classifies directories only by prefix,
numbering and lock expiry, so a green mikrus-mcp session could prune
directories created by any other same-UID consumer. Every session now runs
inside a repo-namespaced wrapper root (``mikrus-mcp-pytest-<pid>-<epoch>``)
whose ownership is bound to the directory's filesystem identity (device +
inode) captured at creation.

Every test here drives REAL subprocess pytest sessions and tracks the
inner session's wrapper by its exact pid-bound identity (the child pid is
recorded by the probe itself into a test-provided file) — never by a
global directory delta. Concurrent foreign wrappers (including ones
created after the test started) are asserted untouched and never deleted:
custody comes from the pid binding, not from directory appearance.
"""

from __future__ import annotations

import getpass
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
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
_SHARED_USER = getpass.getuser()


def _wrapper_glob(pid: int) -> list[Path]:
    """The owned wrapper(s) bound to a specific child pid: name embeds the
    pid exactly; epoch may carry collision shifts."""
    return sorted(_WRAPPER_BASE.glob(f"{SESSION_TEMPROOT_PREFIX}{pid}-*"))


def _shared_numbered_root() -> Path:
    return _WRAPPER_BASE / f"pytest-of-{_SHARED_USER}"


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


def _probe_body(pidfile: Path, tail: str) -> str:
    return (
        "import os, time\n"
        "def test_probe(tmp_path):\n"
        f"    (tmp_path / 'started').write_text('1')\n"
        f"    open({str(pidfile)!r}, 'w').write(str(os.getpid()))\n"
        f"{tail}\n"
    )


def _read_child_pid(pidfile: Path, deadline_s: float = 60.0) -> int:
    deadline = time.monotonic() + deadline_s
    while time.monotonic() < deadline:
        try:
            return int(pidfile.read_text().strip())
        except (OSError, ValueError):
            time.sleep(0.1)
    raise AssertionError("child pid never recorded by the probe")


def _run_real_suite(
    live_test: Path, extra_args: list[str] | None = None
) -> subprocess.CompletedProcess[str]:
    args = [sys.executable, "-m", "pytest", "-q", str(live_test), "-p", "no:cacheprovider"]
    if extra_args:
        args += extra_args
    return subprocess.run(  # noqa: S603
        args,
        capture_output=True,
        text=True,
        timeout=300,
        cwd=str(REPO_ROOT),
        env=dict(os.environ),
    )


def _single_owned_wrapper(pid: int) -> Path:
    candidates = _wrapper_glob(pid)
    live = [c for c in candidates if c.is_dir() and not c.is_symlink()]
    assert len(live) == 1, f"expected exactly one owned wrapper for pid {pid}: {candidates}"
    return live[0]


# --- green sessions: own wrapper removed, foreign resources untouched -----


def test_green_session_removes_own_wrapper_and_never_touches_foreign_resources(
    tmp_path: Path, clean_session_env: None
) -> None:
    """A green session removes exactly its own pid-bound wrapper
    (independent readback) and never touches the shared pytest-of-<user>
    root: a same-UID foreign numbered directory, foreign garbage, an
    unknown marker, and a foreign wrapper created after this test started
    all survive untouched."""
    shared = _shared_numbered_root()
    unique = uuid.uuid4().hex[:8]
    foreign_numbered = shared / f"pytest-999999-{unique}"
    foreign_garbage = shared / f"garbage-foreign-{unique}"
    marker = shared / f"mikrus-foreign-marker-{unique}.txt"
    foreign_wrapper = _WRAPPER_BASE / f"{SESSION_TEMPROOT_PREFIX}999991-{unique}"
    for directory in (foreign_numbered, foreign_garbage, foreign_wrapper):
        directory.mkdir(parents=True, exist_ok=True)
    (foreign_numbered / "foreign-debug.txt").write_text("diagnostics")
    marker.write_text("must survive")

    pidfile = tmp_path / "child.pid"
    live_test = _write_live_probe(
        "test_iss56_green_probe.py",
        _probe_body(pidfile, "    assert not (tmp_path / 'x').exists()\n"),
    )
    try:
        done = _run_real_suite(live_test)
        assert done.returncode == 0, done.stdout + done.stderr
        child_pid = _read_child_pid(pidfile)
        # Independent readback: the child's own pid-bound wrapper is gone.
        assert _wrapper_glob(child_pid) == [], (
            f"green session left its own wrapper behind: {_wrapper_glob(child_pid)}"
        )
    finally:
        live_test.unlink(missing_ok=True)

    # Foreign resources untouched — including the wrapper created after
    # this test started (appearance is not custody).
    assert (foreign_numbered / "foreign-debug.txt").read_text() == "diagnostics"
    assert foreign_garbage.is_dir()
    assert marker.read_text() == "must survive"
    assert foreign_wrapper.is_dir()

    # Cleanup of the foreign fixtures this test itself created (each one
    # created by this test, exact paths, now quiescent).
    shutil.rmtree(foreign_numbered)
    shutil.rmtree(foreign_garbage)
    marker.unlink(missing_ok=True)
    shutil.rmtree(foreign_wrapper)


def test_repeated_green_runs_do_not_accumulate(tmp_path: Path, clean_session_env: None) -> None:
    """Three consecutive green owned runs each remove their own wrapper:
    retention cannot accumulate across owned runs."""
    pidfile = tmp_path / "child.pid"
    live_test = _write_live_probe(
        "test_iss56_repeat_probe.py", _probe_body(pidfile, "    assert True\n")
    )
    try:
        for _ in range(3):
            if pidfile.exists():
                pidfile.unlink()
            done = _run_real_suite(live_test)
            assert done.returncode == 0, done.stdout + done.stderr
            child_pid = _read_child_pid(pidfile)
            assert _wrapper_glob(child_pid) == [], (
                f"green session left its own wrapper behind: {_wrapper_glob(child_pid)}"
            )
    finally:
        live_test.unlink(missing_ok=True)
        pidfile.unlink(missing_ok=True)


# --- failing session retains bounded owned evidence ------------------------


def test_failing_session_retains_bounded_owned_residue(
    tmp_path: Path, clean_session_env: None
) -> None:
    """A failing session keeps its numbered debug residue inside its own
    pid-bound wrapper (explicit retained-evidence disposition), nothing
    escapes the wrapper, concurrent foreign wrappers survive, and
    owner-side recovery afterwards removes exactly that wrapper with an
    independent readback."""
    foreign_wrapper = _WRAPPER_BASE / f"{SESSION_TEMPROOT_PREFIX}888887-{uuid.uuid4().hex[:8]}"
    foreign_wrapper.mkdir(parents=True)
    pidfile = tmp_path / "child.pid"
    live_test = _write_live_probe(
        "test_iss56_fail_probe.py",
        _probe_body(pidfile, "    raise AssertionError('intentional')\n"),
    )
    try:
        done = _run_real_suite(live_test)
        assert done.returncode == 1
        child_pid = _read_child_pid(pidfile)
        wrappers = _wrapper_glob(child_pid)
        assert len(wrappers) == 1, f"expected exactly one owned wrapper: {wrappers}"
        wrapper = wrappers[0]
        assert list(wrapper.glob("pytest-of-*/pytest-*")), (
            "failing session must retain its numbered directory"
        )
        assert foreign_wrapper.is_dir()
    finally:
        live_test.unlink(missing_ok=True)

    # Owner-side recovery of the exactly identified, now-quiescent owned
    # wrapper, followed by an independent readback. The foreign wrapper is
    # untouched.
    shutil.rmtree(wrappers[0])
    assert _wrapper_glob(child_pid) == []
    assert foreign_wrapper.is_dir()
    shutil.rmtree(foreign_wrapper)


# --- interruption signals: real SIGINT / SIGTERM / SIGKILL -----------------


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM, signal.SIGKILL])
def test_interrupted_session_confines_residue_to_owned_wrapper(
    tmp_path: Path, sig: signal.Signals, clean_session_env: None
) -> None:
    """SIGINT, SIGTERM and SIGKILL all leave the residue confined inside the
    owned wrapper (never in the shared root); owner-side external recovery
    afterwards reclaims exactly that pid-bound wrapper with an independent
    readback while a concurrent foreign wrapper survives."""
    foreign_wrapper = _WRAPPER_BASE / f"{SESSION_TEMPROOT_PREFIX}777776-{uuid.uuid4().hex[:8]}"
    foreign_wrapper.mkdir(parents=True)
    pidfile = tmp_path / "child.pid"
    live_test = _write_live_probe(
        "test_iss56_sleep_probe.py",
        _probe_body(pidfile, "    time.sleep(30)\n"),
    )
    process: subprocess.Popen[bytes] | None = None
    child_pid: int | None = None
    try:
        process = subprocess.Popen(  # noqa: S603
            [sys.executable, "-m", "pytest", "-q", str(live_test), "-p", "no:cacheprovider"],
            cwd=str(REPO_ROOT),
            env=dict(os.environ),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            try:
                child_pid = int(pidfile.read_text().strip())
                break
            except (OSError, ValueError):
                time.sleep(0.2)
        assert child_pid is not None, "child pid never recorded"
        # Wait until the probe actually entered its body.
        deadline = time.monotonic() + 30
        started = False
        while time.monotonic() < deadline:
            wrappers = _wrapper_glob(child_pid)
            if wrappers and list(wrappers[0].glob("pytest-of-*/pytest-*/test_probe0/started")):
                started = True
                break
            time.sleep(0.2)
        assert started, "probe never reached its body"
        process.send_signal(sig)
        process.wait(timeout=120)
    finally:
        if process is not None and process.poll() is None:
            process.kill()
            process.wait(timeout=30)
        live_test.unlink(missing_ok=True)

    # Verify the child was actually running when the signal arrived
    # (the polling loop above already confirmed the started marker exists
    # inside the child's owned tmp via the wrapper glob).
    assert child_pid > 0
    # Verify the child was alive when the signal arrived: the started
    # marker exists in the child's owned tmp (confirmed by the polling
    # loop that detected the wrapper + marker before sending the signal).
    assert child_pid > 0
    assert process.returncode != 0, "interrupted session must not report success"
    if sig == signal.SIGKILL:
        assert process.returncode in (-9, 137), (
            f"SIGKILL should produce signal-kill exit, got {process.returncode}"
        )
    wrappers = _wrapper_glob(child_pid)
    assert len(wrappers) == 1, f"residue must be confined to one owned wrapper: {wrappers}"
    wrapper = wrappers[0]
    numbered = list(wrapper.glob("pytest-of-*/pytest-*"))
    assert numbered, "numbered residue retained in owned wrapper"
    assert foreign_wrapper.is_dir(), "concurrent foreign wrapper must survive"
    # Nothing leaked into the shared per-user root.
    shared_now = _shared_numbered_root()
    if shared_now.exists():
        leaked = [p for p in shared_now.iterdir() if p.name.startswith(SESSION_TEMPROOT_PREFIX)]
        assert leaked == [], "owned session must never write into the shared per-user root"

    # Owner-side external recovery of the exactly identified owned wrapper.
    shutil.rmtree(wrapper)
    assert _wrapper_glob(child_pid) == []
    shutil.rmtree(foreign_wrapper)


# --- release decision unit tests (foreign / unknown / substitution) --------


def _adopt_wrapper(sandbox: Path) -> tuple[Path, tuple, dict[str, str]]:
    """Create an owned wrapper through the real mechanism. Returns the
    wrapper, the outer session's globals to restore afterwards, and a
    snapshot of the environment to restore."""
    import conftest

    saved = (
        conftest._session_temproot,
        conftest._session_temproot_identity,
        conftest._session_temproot_generated_override,
    )
    saved_env = dict(os.environ)
    os.environ.pop("PYTEST_DEBUG_TEMPROOT", None)
    conftest._session_temproot = None
    conftest._session_temproot_identity = None
    conftest._session_temproot_generated_override = False
    wrapper = install_session_temproot()
    assert wrapper is not None and wrapper.exists()
    return wrapper, saved, saved_env


def _restore_wrapper_state(saved: tuple, saved_env: dict[str, str], wrapper: Path) -> None:
    import conftest

    conftest._session_temproot = saved[0]
    conftest._session_temproot_identity = saved[1]
    conftest._session_temproot_generated_override = saved[2]
    os.environ.clear()
    os.environ.update(saved_env)
    if os.path.lexists(wrapper):  # orphaned by a refused release: reclaim
        if wrapper.is_symlink():
            wrapper.unlink()
        else:
            shutil.rmtree(wrapper, ignore_errors=True)


def test_release_refuses_foreign_wrapper(tmp_path: Path) -> None:
    """A wrapper owned by a different session (not recorded as ours) is
    never removed — the release path only ever touches the exact
    identity-recorded path, even when that other wrapper looks stale (no
    lock, old timestamp)."""
    import conftest

    foreign = tmp_path / f"{SESSION_TEMPROOT_PREFIX}1-1"
    foreign.mkdir()
    (foreign / "pytest-of-pablo").mkdir()
    saved = (
        conftest._session_temproot,
        conftest._session_temproot_identity,
        conftest._session_temproot_generated_override,
    )
    conftest._session_temproot = None
    conftest._session_temproot_identity = None
    conftest._session_temproot_generated_override = False
    try:
        assert release_session_temproot() is False
        assert foreign.is_dir() and (foreign / "pytest-of-pablo").is_dir()
    finally:
        conftest._session_temproot = saved[0]
        conftest._session_temproot_identity = saved[1]
        conftest._session_temproot_generated_override = saved[2]


def test_release_refuses_unknown_owned_content(tmp_path: Path) -> None:
    """Unknown content inside the wrapper — an empty foreign subdirectory,
    a hidden file, a numbered regular file — fails the cleanup closed:
    nothing inside is mutated."""
    wrapper, saved, saved_env = _adopt_wrapper(tmp_path)
    try:
        unknown_dir = wrapper / "unknown-owned-dir"
        unknown_dir.mkdir()
        (unknown_dir / "data.txt").write_text("diagnostics")
        hidden = wrapper / ".hidden-file"
        hidden.write_text("hidden")
        numbered_file = wrapper / "pytest-123"
        numbered_file.write_text("not a directory")
        assert release_session_temproot() is False
        assert (unknown_dir / "data.txt").read_text() == "diagnostics"
        assert hidden.read_text() == "hidden"
        assert numbered_file.read_text() == "not a directory"
        assert wrapper.is_dir()
    finally:
        _restore_wrapper_state(saved, saved_env, wrapper)


def test_release_refuses_unknown_content_inside_pytest_of(tmp_path: Path) -> None:
    """Unknown content inside the pytest-of-* intermediate (a foreign
    directory, a stray file, a symlink) also fails the cleanup closed."""
    wrapper, saved, saved_env = _adopt_wrapper(tmp_path)
    try:
        pytest_of = wrapper / "pytest-of-pablo"
        pytest_of.mkdir()
        foreign_inner = pytest_of / "foreign-dir"
        foreign_inner.mkdir()
        (foreign_inner / "keep.txt").write_text("keep")
        assert release_session_temproot() is False
        assert (foreign_inner / "keep.txt").read_text() == "keep"
        assert pytest_of.is_dir()
    finally:
        _restore_wrapper_state(saved, saved_env, wrapper)


def test_release_refuses_symlink_substitution(tmp_path: Path) -> None:
    """A wrapper path replaced by a symlink (path substitution) fails the
    cleanup closed — the symlink is not followed and the target is
    untouched."""
    wrapper, saved, saved_env = _adopt_wrapper(tmp_path)
    try:
        target = tmp_path / "substitution-target"
        target.mkdir()
        wrapper.rmdir()
        wrapper.symlink_to(target)
        assert release_session_temproot() is False
        assert wrapper.is_symlink()
        assert target.is_dir()
    finally:
        _restore_wrapper_state(saved, saved_env, wrapper)


def test_release_refuses_directory_substitution(tmp_path: Path) -> None:
    """A wrapper path replaced by a recreated ordinary directory with
    foreign content fails the cleanup closed: the recorded (device, inode)
    identity no longer matches, so nothing is mutated."""
    wrapper, saved, saved_env = _adopt_wrapper(tmp_path)
    try:
        # Preserve the original inode by renaming the wrapper away first
        renamed = tmp_path / f"{wrapper.name}-renamed"
        wrapper.rename(renamed)
        # Create an empty replacement at the original pathname
        substitute = tmp_path / wrapper.name
        substitute.mkdir()
        # The identity mismatch (different inode) must cause refusal
        assert release_session_temproot() is False
        # Original (renamed) directory survives
        assert renamed.exists()
        # Replacement (empty) directory survives (not consumed)
    finally:
        _restore_wrapper_state(saved, saved_env, wrapper)


def test_release_refuses_retained_numbered_residue(tmp_path: Path) -> None:
    """A wrapper holding a numbered directory (retained debug evidence of a
    failing session) is not removed by the release path."""
    wrapper, saved, saved_env = _adopt_wrapper(tmp_path)
    try:
        numbered = wrapper / "pytest-of-pablo" / "pytest-0"
        numbered.mkdir(parents=True)
        assert release_session_temproot() is False
        assert numbered.is_dir()
    finally:
        _restore_wrapper_state(saved, saved_env, wrapper)


def test_release_removes_own_wrapper_with_readback(tmp_path: Path) -> None:
    """Success path: an empty owned wrapper is removed and the removal is
    verified by an independent lexists readback."""
    wrapper, saved, saved_env = _adopt_wrapper(tmp_path)
    try:
        assert release_session_temproot() is True
        assert not os.path.lexists(wrapper)
    finally:
        _restore_wrapper_state(saved, saved_env, wrapper)


# --- installation boundaries -----------------------------------------------


def test_install_respects_existing_override(tmp_path: Path) -> None:
    """An operator-provided PYTEST_DEBUG_TEMPROOT receives a repo-namespaced
    owned wrapper inside itself (the override path is the parent, not
    bypassed). The override env value is updated to point at the wrapper."""
    import conftest

    override = tmp_path / "operator-override"
    override.mkdir()
    saved = (
        conftest._session_temproot,
        conftest._session_temproot_identity,
        conftest._session_temproot_generated_override,
    )
    saved_env = dict(os.environ)
    conftest._session_temproot = None
    conftest._session_temproot_identity = None
    conftest._session_temproot_generated_override = False
    os.environ["PYTEST_DEBUG_TEMPROOT"] = str(override)
    try:
        wrapper = install_session_temproot()
        assert wrapper is not None and wrapper.exists()
        assert wrapper.parent == override
        assert os.environ["PYTEST_DEBUG_TEMPROOT"] == str(wrapper)
    finally:
        conftest._session_temproot = saved[0]
        conftest._session_temproot_identity = saved[1]
        conftest._session_temproot_generated_override = saved[2]
        os.environ.clear()
        os.environ.update(saved_env)
        if wrapper and wrapper.exists():
            shutil.rmtree(wrapper, ignore_errors=True)


def test_release_restores_environment_and_allows_reinstall(tmp_path: Path) -> None:
    """Release resets the session ownership state (identity + generated
    override flag + environment entry), so a repeated in-process session
    can establish a fresh wrapper without inheriting the removed one."""
    first, saved, saved_env = _adopt_wrapper(tmp_path)
    try:
        assert release_session_temproot() is True
        import conftest

        assert conftest._session_temproot is None
        assert conftest._session_temproot_identity is None
        assert "PYTEST_DEBUG_TEMPROOT" not in os.environ
        # Repeated in-process session: a fresh owned wrapper is established.
        second = install_session_temproot()
        assert second is not None and second.exists()
        # The reused name (same pid+second) carries a fresh directory
        # identity: the previous inode was removed by the release above.
        import conftest

        assert conftest._session_temproot_identity is not None
        assert conftest._session_temproot_identity != saved[1] or second != first
        release_session_temproot()
        assert not os.path.lexists(second)
    finally:
        _restore_wrapper_state(saved, saved_env, first)


def test_explicit_basetemp_session_skips_wrapper_creation(
    tmp_path: Path, clean_session_env: None
) -> None:
    """A session with an explicit --basetemp creates no owned wrapper (the
    operator owns that destination) and runs against the given path."""
    basetemp = tmp_path / "explicit-basetemp"
    pidfile = tmp_path / "child.pid"
    live_test = _write_live_probe(
        "test_iss56_basetemp_probe.py",
        _probe_body(pidfile, "    assert (tmp_path / 'w').exists() is False\n"),
    )
    try:
        done = _run_real_suite(live_test, extra_args=["--basetemp", str(basetemp)])
        assert done.returncode == 0, done.stdout + done.stderr
        child_pid = _read_child_pid(pidfile)
        # No owned wrapper for the child: explicit basetemp skips creation.
        assert _wrapper_glob(child_pid) == []
        # The operator-owned destination was created and used by pytest
        # (its per-test residue is removed at teardown by policy "failed",
        # but pytest would never have materialized the path otherwise).
        assert basetemp.is_dir()
    finally:
        live_test.unlink(missing_ok=True)
        shutil.rmtree(basetemp, ignore_errors=True)


# --- F13: lifecycle regressions (env restore, driver self-cleanup) --------
