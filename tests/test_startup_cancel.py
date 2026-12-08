"""Cancellation and failed startup termination without real process operations."""

import asyncio
from pathlib import Path
import signal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from fastapi import FastAPI
from fastapi.testclient import TestClient
import psutil
import pytest

from mcpanel import db, main
from mcpanel.api import lifecycle
from mcpanel.core import process, runtime
from mcpanel.models import ProfileStatus, RuntimeState


@pytest.fixture
def state(monkeypatch: pytest.MonkeyPatch) -> RuntimeState:
    tracked = RuntimeState(
        profile_id="fixture", status=ProfileStatus.STARTING,
        pid=12345, pid_create_time=100,
    )
    monkeypatch.setattr(db, "get_runtime_state", lambda _profile_id: tracked)
    monkeypatch.setattr(db, "get_profile", lambda _profile_id: SimpleNamespace(id="fixture", name="Fixture"))
    monkeypatch.setattr(db, "update_runtime_state", Mock())
    monkeypatch.setattr(runtime, "_startup_tasks", {})
    return tracked


@pytest.mark.parametrize("stopped", [False, True])
@pytest.mark.parametrize("watched", [False, True])
def test_cancel_route_reports_confirmed_exit(
    state: RuntimeState, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    stopped: bool, watched: bool,
) -> None:
    monkeypatch.setattr(runtime, "_terminate_starting_process", AsyncMock(return_value=stopped))
    monkeypatch.setattr(process, "is_process_alive", lambda *_args: True)
    monkeypatch.setattr(runtime, "_panel_shutting_down", False)
    log_path = tmp_path / "synthetic.log"
    log_path.write_text("Still starting\n")
    app = FastAPI()
    app.include_router(lifecycle.router)

    if watched:
        async def cancel_watcher() -> dict:
            task = asyncio.create_task(runtime._watch_startup(
                SimpleNamespace(name="Fixture"), state, log_path, 0,
            ))
            runtime._startup_tasks[state.profile_id] = task
            await asyncio.sleep(0)
            try:
                return await lifecycle.cancel_start_profile(state.profile_id)
            finally:
                await asyncio.gather(task, return_exceptions=True)

        if stopped:
            result = asyncio.run(cancel_watcher())
            assert result["status"] == "stopped"
        else:
            from fastapi import HTTPException
            with pytest.raises(HTTPException) as error:
                asyncio.run(cancel_watcher())
            assert error.value.status_code == 409
            assert "use Stop" in error.value.detail
    else:
        response = TestClient(app).post("/api/lifecycle/fixture/cancel-start")
        assert response.status_code == (200 if stopped else 409)
        if not stopped:
            assert "use Stop" in response.json()["detail"]

    assert state.status == (ProfileStatus.STOPPED if stopped else ProfileStatus.CRASHED)
    assert (state.pid, state.pid_create_time) == ((None, None) if stopped else (12345, 100))


def test_cancel_watcher_before_its_first_run(
    state: RuntimeState, monkeypatch: pytest.MonkeyPatch,
) -> None:
    terminate = AsyncMock(return_value=True)
    monkeypatch.setattr(runtime, "_terminate_starting_process", terminate)

    async def cancel() -> None:
        task = asyncio.create_task(asyncio.sleep(10))
        runtime._startup_tasks[state.profile_id] = task
        await runtime.cancel_startup(state.profile_id)

    asyncio.run(cancel())
    terminate.assert_awaited_once_with(12345, 100)
    assert state.status == ProfileStatus.STOPPED


@pytest.mark.parametrize("alive", [False, True])
def test_retained_identity_reconciles_to_existing_stop_flow(
    state: RuntimeState, monkeypatch: pytest.MonkeyPatch, alive: bool,
) -> None:
    state.status = ProfileStatus.CRASHED
    monkeypatch.setattr(db, "list_profiles_with_states", lambda: [(None, state)])
    monkeypatch.setattr(process, "is_server_alive", lambda *_args: alive)
    main._reconcile_servers_once()
    assert state.status == (ProfileStatus.RUNNING if alive else ProfileStatus.CRASHED)
    assert (state.pid, state.pid_create_time) == ((12345, 100) if alive else (None, None))
    if alive:
        send_stop = AsyncMock()
        monkeypatch.setattr(runtime.rcon, "send_command", send_stop)
        monkeypatch.setattr(process, "wait_for_group_exit", lambda *_args: True)
        monkeypatch.setattr(runtime.backups, "maybe_auto_backup", Mock())
        monkeypatch.setattr(db, "claim_runtime_state", Mock(return_value=True))
        app = FastAPI()
        app.include_router(lifecycle.router)
        # The process helper and RCON are doubles, so this exercises only routing/state.
        profile = SimpleNamespace(id="fixture", name="Fixture", rcon_port=25575, rcon_password="fixture")
        monkeypatch.setattr(db, "get_profile", lambda _profile_id: profile)
        response = TestClient(app).post("/api/lifecycle/fixture/stop")
        assert response.status_code == 200
        assert response.json()["status"] == "stopped"
        assert state.pid is None
        send_stop.assert_awaited_once()


def test_termination_preserves_verified_survivor(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(process, "is_server_alive", lambda *_args: True)
    signal_process = Mock(return_value=False)
    monkeypatch.setattr(process, "send_signal", signal_process)
    monkeypatch.setattr(process, "wait_for_group_exit", lambda *_args: False)
    assert not asyncio.run(runtime._terminate_starting_process(12345, 100))
    assert signal_process.call_args_list[0].args == (12345, 100, signal.SIGTERM)
    assert signal_process.call_args_list[1].args == (12345, 100, signal.SIGKILL)


def test_target_exits_while_termination_is_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(process, "is_server_alive", Mock(side_effect=[True, False]))
    monkeypatch.setattr(process, "send_signal", Mock(return_value=False))
    monkeypatch.setattr(process, "wait_for_group_exit", lambda *_args: False)
    assert asyncio.run(runtime._terminate_starting_process(12345, 100))


@pytest.mark.parametrize("reused", [False, True])
def test_already_exited_target_does_not_signal_unrelated_pid(
    monkeypatch: pytest.MonkeyPatch, reused: bool,
) -> None:
    if reused:
        monkeypatch.setattr(process.psutil, "Process", lambda _pid: SimpleNamespace(
            status=lambda: "running", create_time=lambda: 200,
        ))
    else:
        def missing(_pid: int) -> None:
            raise psutil.NoSuchProcess(_pid)
        monkeypatch.setattr(process.psutil, "Process", missing)
    monkeypatch.setattr(process, "process_group_alive", lambda _pid: reused)
    kill = Mock()
    monkeypatch.setattr(process.os, "killpg", kill)
    assert asyncio.run(runtime._terminate_starting_process(12345, 100))
    kill.assert_not_called()


def test_cancel_already_stopped_profile_is_idempotent(
    state: RuntimeState, monkeypatch: pytest.MonkeyPatch,
) -> None:
    state.status = ProfileStatus.STOPPED
    state.pid = None
    state.pid_create_time = None
    terminate = AsyncMock()
    monkeypatch.setattr(runtime, "_terminate_starting_process", terminate)
    app = FastAPI()
    app.include_router(lifecycle.router)
    response = TestClient(app).post("/api/lifecycle/fixture/cancel-start")
    assert response.status_code == 200
    assert response.json()["status"] == "stopped"
    terminate.assert_not_awaited()
