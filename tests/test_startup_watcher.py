"""Startup scanning regressions using synthetic logs and process doubles."""

import asyncio
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from mcpanel import main
from mcpanel.api import lifecycle
from mcpanel.core import runtime
from mcpanel.models import ProfileStatus, RuntimeState

READY = b'Done (1.234s)! For help, type "help"\n'
NOISE = b"Ordinary startup output\n" * 500
READ_SIZE = 256 * 1024
WatchResult = tuple[RuntimeState, AsyncMock, Mock, Mock]
WatchStartup = Callable[..., WatchResult]


@pytest.fixture
def watch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> WatchStartup:
    monkeypatch.setattr(runtime, "_startup_events", [])

    def run(
        content: bytes,
        *,
        alive: bool = True,
        stopped: bool = True,
        group_alive: bool = False,
        after_read: Callable[[Path], None] | None = None,
        start_offset: int = 0,
    ) -> WatchResult:
        log_path = tmp_path / "synthetic.log"
        log_path.write_bytes(content)
        state = RuntimeState(
            profile_id="fixture",
            status=ProfileStatus.STARTING,
            pid=12345,
            pid_create_time=100,
        )
        terminate = AsyncMock(return_value=stopped)
        update = Mock()
        event = Mock(wraps=runtime._record_startup_event)
        clock = iter([0, 1, 2, 3, 301])

        async def sleep(_delay: float) -> None:
            if after_read:
                after_read(log_path)

        async def run_watcher() -> None:
            with monkeypatch.context() as scoped:
                scoped.setattr(runtime.asyncio, "get_running_loop", lambda: SimpleNamespace(time=lambda: next(clock, 301)))
                scoped.setattr(runtime.asyncio, "sleep", sleep)
                scoped.setattr(runtime.process, "is_process_alive", lambda *_args: alive)
                scoped.setattr(runtime.process, "process_group_alive", lambda *_args: group_alive)
                scoped.setattr(runtime.process, "is_server_alive", lambda *_args: alive or group_alive)
                scoped.setattr(runtime.process, "send_signal", Mock(return_value=True))
                scoped.setattr(runtime.process, "wait_for_group_exit", Mock(return_value=stopped))
                scoped.setattr(runtime, "_terminate_starting_process", terminate)
                scoped.setattr(runtime.db, "update_runtime_state", update)
                scoped.setattr(runtime, "_record_startup_event", event)
                stat = log_path.stat()
                await runtime._watch_startup(
                    SimpleNamespace(id="fixture", name="Fixture"),
                    state, log_path, start_offset, (stat.st_dev, stat.st_ino),
                )

        asyncio.run(run_watcher())
        return state, terminate, update, event

    return run


def assert_running(result: WatchResult) -> None:
    state, terminate, update, event = result
    assert state.status == ProfileStatus.RUNNING
    assert state.pid == 12345
    terminate.assert_not_awaited()
    update.assert_called_once_with(state)
    event.assert_not_called()


def test_readiness_survives_noisy_chunk(watch: WatchStartup) -> None:
    assert_running(watch(READY + NOISE))


def test_readiness_split_between_full_reads_with_noisy_suffix(watch: WatchStartup) -> None:
    first_read = b"x" * (READ_SIZE - len(b"Done ")) + b"Done "
    assert_running(watch(first_read + READY[len(b"Done "):] + NOISE))


def test_readiness_split_between_polling_reads(watch: WatchStartup) -> None:
    def append_remainder(path: Path) -> None:
        with path.open("ab") as stream:
            stream.write(READY[len(b"Done "):])

    assert_running(watch(b"Done ", after_read=append_remainder))


def test_dependency_failure_wins_over_readiness_in_same_chunk(watch: WatchStartup) -> None:
    state, terminate, _, event = watch(b"Mod resolution failed\n" + NOISE + READY)
    assert state.status == ProfileStatus.CRASHED
    terminate.assert_awaited_once_with(12345, 100)
    assert "mod dependency resolution" in event.call_args.args[1]


def test_dependency_marker_split_between_reads(watch: WatchStartup) -> None:
    marker = b"Mod resolution failed"
    first_read = b"x" * (READ_SIZE - 10) + marker[:10]
    state, terminate, _, event = watch(first_read + marker[10:] + NOISE)
    assert state.status == ProfileStatus.CRASHED
    terminate.assert_awaited_once()
    assert "mod dependency resolution" in event.call_args.args[1]


@pytest.mark.parametrize("replacement", ["rotate", "truncate"])
def test_readiness_prefix_is_not_joined_across_log_reset(watch: WatchStartup, replacement: str) -> None:
    def replace_log(path: Path) -> None:
        if replacement == "rotate":
            path.rename(path.with_suffix(".old"))
            path.write_bytes(b"(")
        else:
            path.write_bytes(b"(")

    state, terminate, _, _ = watch(b"Done ", after_read=replace_log)
    assert state.status == ProfileStatus.CRASHED
    terminate.assert_awaited_once()


def test_incomplete_readiness_token_times_out(watch: WatchStartup) -> None:
    state, terminate, _, event = watch(b"Done ")
    assert state.status == ProfileStatus.CRASHED
    terminate.assert_awaited_once()
    assert "five minutes" in event.call_args.args[1]


def test_previous_start_readiness_is_ignored(watch: WatchStartup) -> None:
    state, terminate, _, _ = watch(READY + b"Starting again\n", start_offset=len(READY))
    assert state.status == ProfileStatus.CRASHED
    terminate.assert_awaited_once()


def test_exit_before_ready_keeps_existing_error(watch: WatchStartup) -> None:
    state, terminate, _, event = watch(b"ordinary output\n", alive=False)
    assert state.status == ProfileStatus.CRASHED
    terminate.assert_not_awaited()
    assert "exited before becoming ready" in event.call_args.args[1]


@pytest.mark.parametrize("content", [b"Mod resolution failed\n", b"Still starting\n"])
def test_failed_startup_termination_retains_identity(watch: WatchStartup, content: bytes) -> None:
    state, terminate, _, event = watch(content, stopped=False)
    assert state.status == ProfileStatus.CRASHED
    assert (state.pid, state.pid_create_time) == (12345, 100)
    terminate.assert_awaited_once()
    assert "could not be confirmed" in event.call_args.args[1]


def test_orphan_group_surviving_kill_retains_identity(watch: WatchStartup) -> None:
    state, _, update, _ = watch(b"Output\n", alive=False, group_alive=True, stopped=False)
    assert state.status == ProfileStatus.CRASHED
    assert (state.pid, state.pid_create_time) == (12345, 100)
    update.assert_called_once_with(state)


@pytest.mark.parametrize("endpoint", ["/api/heartbeat", "/api/lifecycle/startup-events"])
@pytest.mark.parametrize(
    ("content", "phase", "disk"),
    [
        (b'Preparing level "private-path-token"\njava.io.IOException: No space left on device\n', "world_preparation", True),
        (b'Preparing spawn area\nunknown private-path-token\n', "world_preparation", False),
        (b"unknown private-path-token\n", "startup", False),
    ],
)
def test_startup_failure_events_through_api(
    watch: WatchStartup, monkeypatch: pytest.MonkeyPatch,
    endpoint: str, content: bytes, phase: str, disk: bool,
) -> None:
    state, _, _, _ = watch(content, alive=False)
    assert state.status == ProfileStatus.CRASHED
    monkeypatch.setattr(main.db, "list_profiles_with_states", lambda: [])
    app = FastAPI()
    app.get("/api/heartbeat")(main.heartbeat)
    app.include_router(lifecycle.router)
    client = TestClient(app)
    response = client.get(endpoint)
    assert response.status_code == 200
    event, = response.json()["events"]
    assert event["severity"] == "error"
    assert event["phase"] == phase
    assert "private-path-token" not in event["message"]
    assert "console" in event["message"]
    assert ("ran out of disk space" in event["message"]) == disk
    if disk:
        assert "Free disk space" in event["message"]
    assert client.get(endpoint).json()["events"] == []


def test_split_disk_marker_survives_noise(watch: WatchStartup) -> None:
    prefix = b"Preparing level fixture\n"
    first = prefix + b"x" * (READ_SIZE - len(prefix) - len(b"\nNo space left ")) + b"\nNo space left "
    _, _, _, event = watch(first + b"on device\n" + NOISE, alive=False)
    assert event.call_args.kwargs["phase"] == "world_preparation"
    assert "ran out of disk space" in event.call_args.args[1]


def test_previous_attempt_diagnostics_are_ignored(watch: WatchStartup) -> None:
    old = b"Preparing level fixture\nNo space left on device\n"
    _, _, _, event = watch(old + b"unknown exit\n", alive=False, start_offset=len(old))
    assert event.call_args.kwargs["phase"] == "startup"
    assert "disk space" not in event.call_args.args[1]


@pytest.mark.parametrize("reset", ["rotate", "truncate"])
def test_disk_prefix_is_not_joined_across_reset(watch: WatchStartup, reset: str) -> None:
    def replace_log(path: Path) -> None:
        if reset == "rotate":
            path.rename(path.with_suffix(".old"))
        path.write_bytes(b"on device\n")

    _, _, _, event = watch(b"No space left ", after_read=replace_log)
    assert "disk space" not in event.call_args.args[1]


def test_similar_unknown_message_does_not_guess_disk_exhaustion(watch: WatchStartup) -> None:
    _, _, _, event = watch(b"No space left on devices\n", alive=False)
    assert "disk space" not in event.call_args.args[1]


def test_dependency_failure_keeps_precedence_over_disk_failure(watch: WatchStartup) -> None:
    _, _, _, event = watch(b"Mod resolution failed\nPreparing level fixture\nNo space left on device\n")
    assert event.call_args.kwargs["phase"] == "dependency_resolution"
    assert "mod dependency resolution" in event.call_args.args[1]
    assert "ran out of disk space" not in event.call_args.args[1]


def test_event_contract_for_warning_and_information(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runtime, "_startup_events", [])
    profile = SimpleNamespace(id="fixture", name="Fixture")
    runtime.record_startup_warning(profile, "Ports were reassigned.")
    runtime._record_startup_event(profile, "Preparation complete.", severity="info", phase="preflight")
    warning, information = runtime.drain_startup_events()
    assert warning["severity"] == "warning"
    assert information["severity"] == "info"
    assert warning["phase"] == information["phase"] == "preflight"
