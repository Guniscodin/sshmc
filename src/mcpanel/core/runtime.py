import asyncio
import logging
import re
import shutil
import signal
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from mcpanel.models import Profile, RuntimeState, ProfileStatus
from mcpanel.config import PROFILES_DIR
from mcpanel.core import process, rcon, housekeeping, backups, server_properties, workspace
from mcpanel import db

logger = logging.getLogger(__name__)

_startup_tasks: dict[str, asyncio.Task] = {}
_startup_events: list[dict[str, str]] = []
_panel_shutting_down = False
_DEPENDENCY_FAILURE_MARKERS = (
    "Mod resolution failed",
    "Some of your mods are incompatible",
    "Incompatible mods found",
    "Missing or unsupported mandatory dependenc",
    "requires any version of ",
)


def drain_startup_events() -> list[dict[str, str]]:
    events = list(_startup_events)
    _startup_events.clear()
    return events


def _record_startup_event(
    profile: Profile, message: str, *,
    severity: Literal["error", "warning", "info"] = "error",
    phase: str = "startup",
) -> None:
    _startup_events.append({
        "profile_id": profile.id, "profile_name": profile.name, "message": message,
        "severity": severity, "phase": phase,
    })
    del _startup_events[:-50]


def record_startup_warning(profile: Profile, message: str) -> None:
    _record_startup_event(profile, message, severity="warning", phase="preflight")


def _startup_exit_message(phase: str, disk_exhausted: bool) -> str:
    if disk_exhausted:
        context = "world preparation" if phase == "world_preparation" else "startup"
        return (
            f"Minecraft ran out of disk space during {context}. "
            "Free disk space on the server host, then retry Start. "
            "Open this profile's console for details."
        )
    if phase == "world_preparation":
        return "Minecraft exited during world preparation before becoming ready. Open this profile's console for the startup error."
    return "Minecraft exited before becoming ready. Check the server console for the startup error."


async def _terminate_starting_process(pid: int, create_time: float) -> bool:
    """Stop the whole detached launch group, including run.sh's Java child."""
    if not process.is_server_alive(pid, create_time):
        return True
    process.send_signal(pid, create_time, signal.SIGTERM)
    exited = await asyncio.to_thread(process.wait_for_group_exit, pid, 8)
    if not exited:
        process.send_signal(pid, create_time, signal.SIGKILL)
        exited = await asyncio.to_thread(process.wait_for_group_exit, pid, 5)
    return exited or not process.is_server_alive(pid, create_time)


async def shutdown_starting_servers() -> None:
    """Stop startup watchers without stopping the detached Minecraft processes."""
    global _panel_shutting_down
    _panel_shutting_down = True
    tasks = list(_startup_tasks.values())
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


def _load_saved_server_settings(profile_id: str) -> dict[str, str]:
    return server_properties.read_saved_settings(profile_id)


def _generate_server_properties(profile: Profile, server_dir: Path) -> None:
    """Generates or updates server.properties with our custom profile settings."""
    props_path = server_dir / "server.properties"
    logger.info(f"Updating server.properties (Port: {profile.port}, RCON Port: {profile.rcon_port})")

    properties = server_properties.read_properties(props_path)

    # Apply the user's saved server settings, then let the panel-managed keys
    # (ports, RCON, MOTD) win so they are never overridden.
    properties.update(_load_saved_server_settings(profile.id))

    description = (profile.description or "").strip()
    motd_value = " ".join(description.split()) if description else f"SSHMC - {profile.name}"

    properties.update({
        "server-port": str(profile.port),
        "enable-rcon": "true",
        "rcon.port": str(profile.rcon_port),
        "rcon.password": profile.rcon_password,
        "motd": motd_value,
    })

    # Respect the saved white-list setting (default true only if never set).
    # enforce-whitelist stays consistent with whether white-list is active.
    if "white-list" not in properties:
        properties["white-list"] = "true"
    white_list_enabled = properties["white-list"].strip().lower() == "true"
    if "enforce-whitelist" not in properties:
        properties["enforce-whitelist"] = "true" if white_list_enabled else "false"

    server_properties.write_properties(props_path, properties)


def _apply_server_icon(profile: Profile, server_dir: Path) -> None:
    """Copies the profile's uploaded 64x64 icon into the server folder."""
    icon_source = PROFILES_DIR / profile.id / "server_icon.png"
    if not icon_source.is_file() or icon_source.is_symlink():
        return
    target = server_dir / "server-icon.png"
    try:
        shutil.copyfile(icon_source, target)
        logger.info("Applied server icon from %s", icon_source.name)
    except OSError as exc:
        logger.warning("Could not apply the server icon: %s", exc)


def _build_java_command(profile: Profile, server_dir: Path) -> list[str]:
    """Constructs the startup command. Handles modern Forge/NeoForge run.sh."""
    run_sh = server_dir / "run.sh"

    if run_sh.exists():
        # Modern Forge/NeoForge: write RAM to user_jvm_args.txt and run run.sh
        jvm_args_path = server_dir / "user_jvm_args.txt"
        with open(jvm_args_path, "w", encoding="utf-8") as f:
            f.write(f"-Xmx{profile.ram_mb}M\n")
            f.write(f"-Xms{profile.ram_mb}M\n")
        logger.info("Using run.sh for server execution (Forge/NeoForge)")
        return ["sh", "run.sh", "nogui"]
    else:
        # Vanilla/Fabric: use standard java -jar
        return [
            profile.java_path,
            f"-Xmx{profile.ram_mb}M",
            f"-Xms{profile.ram_mb}M",
            "-jar", "server.jar",
            "nogui"
        ]


async def start_server(profile: Profile) -> RuntimeState:
    """Starts a server and returns its new RuntimeState."""
    server_dir = workspace.server_dir(profile)
    log_path = PROFILES_DIR / profile.id / "logs" / "latest.log"

    if not server_dir.exists():
        raise FileNotFoundError(f"Server directory missing for {profile.name}. Run sync first.")

    await asyncio.to_thread(housekeeping.prune_server_artifacts, profile.id)
    await asyncio.to_thread(housekeeping.prune_unreferenced_mod_caches, profile)

    # 1. Auto-accept the Minecraft EULA
    # 2. Generate server.properties (Fixes port and RCON issues)
    def _prepare_server_files() -> None:
        eula_path = server_dir / "eula.txt"
        if not eula_path.exists():
            logger.info("Generating eula.txt (eula=true)")
            with open(eula_path, "w", encoding="utf-8") as f:
                f.write("eula=true\n")
        _generate_server_properties(profile, server_dir)
        workspace.ensure_world_links(profile)
        _apply_server_icon(profile, server_dir)

    await asyncio.to_thread(_prepare_server_files)

    # 3. Spawn the process
    logger.info(f"Starting server for profile '{profile.name}'...")
    cmd = await asyncio.to_thread(_build_java_command, profile, server_dir)

    await asyncio.to_thread(process.prepare_server_log, log_path)
    if log_path.exists():
        log_stat = log_path.stat()
        start_offset = log_stat.st_size
        start_identity: tuple[int, int] | None = (log_stat.st_dev, log_stat.st_ino)
    else:
        start_offset = 0
        start_identity = None
    pid, create_time = await asyncio.to_thread(
        process.spawn_detached_process, cmd, server_dir, log_path
    )
    state = RuntimeState(
        profile_id=profile.id,
        status=ProfileStatus.STARTING,
        pid=pid,
        pid_create_time=create_time,
        started_at=datetime.now(timezone.utc)
    )
    db.update_runtime_state(state)

    # Readiness is watched in the background so an HTTP request (and Uvicorn's
    # graceful shutdown) never waits five minutes for a broken mod set.
    task = asyncio.create_task(_watch_startup(profile, state, log_path, start_offset, start_identity))
    _startup_tasks[profile.id] = task
    task.add_done_callback(lambda done, profile_id=profile.id: _startup_tasks.pop(profile_id, None) if _startup_tasks.get(profile_id) is done else None)
    return state


async def _watch_startup(
    profile: Profile,
    state: RuntimeState,
    log_path: Path,
    start_offset: int,
    start_identity: tuple[int, int] | None = None,
) -> None:
    pid, create_time = state.pid, state.pid_create_time
    if not pid or not create_time:
        return
    deadline = asyncio.get_running_loop().time() + 300
    log_position = start_offset
    log_identity = start_identity
    recent_output = ""
    scan_overlap = ""
    startup_phase = "startup"
    disk_exhausted = False
    disk_marker = "No space left on device"
    preparation_markers = ("Preparing level", "Preparing spawn area")
    overlap_size = max(len(marker) for marker in (
        *_DEPENDENCY_FAILURE_MARKERS, "Done (", disk_marker, *preparation_markers,
    )) - 1
    try:
        while asyncio.get_running_loop().time() < deadline:
            read_full_chunk = False
            if log_path.exists():
                try:
                    current_stat = log_path.stat()
                    current_identity = (current_stat.st_dev, current_stat.st_ino)
                    if (log_identity is not None and current_identity != log_identity) or current_stat.st_size < log_position:
                        log_position = 0
                        scan_overlap = ""
                    log_identity = current_identity
                except OSError:
                    pass
                # Bound each read; the watcher keeps only the tail anyway, and
                # an unlucky poll after a log burst shouldn't allocate MBs here.
                with open(log_path, "rb") as log_file:
                    log_file.seek(log_position)
                    new_bytes = log_file.read(256 * 1024)
                    log_position += len(new_bytes)
                if new_bytes:
                    read_full_chunk = len(new_bytes) == 256 * 1024
                    new_output = new_bytes.decode("utf-8", errors="replace")
                    # Scan the entire bounded read before trimming diagnostics.
                    # Retain only enough overlap to complete a split marker.
                    # Any complete failure/readiness marker returns immediately,
                    # so this overlap cannot replay a previously handled marker.
                    scan_output = scan_overlap + new_output
                    scan_overlap = scan_output[-overlap_size:]
                    recent_output = (recent_output + new_output)[-8000:]
                    scan_lower = scan_output.lower()
                    if any(marker.lower() in scan_lower for marker in preparation_markers):
                        startup_phase = "world_preparation"
                    if re.search(r"\bNo space left on device\b", scan_output, re.IGNORECASE):
                        disk_exhausted = True
                    dependency_error = next((marker for marker in _DEPENDENCY_FAILURE_MARKERS if marker.lower() in scan_lower), None)
                    if dependency_error:
                        excerpt = recent_output[-1500:].strip()
                        stopped = await _terminate_starting_process(pid, create_time)
                        state.status = ProfileStatus.CRASHED
                        if stopped:
                            state.pid = None
                            state.pid_create_time = None
                        db.update_runtime_state(state)
                        preparing = startup_phase == "world_preparation"
                        missing_match = re.search(r"requires any version of ([\w.-]+), which is missing", recent_output, re.IGNORECASE)
                        missing = f" Required dependency '{missing_match.group(1)}' was not found." if missing_match else " A required mod dependency was not found."
                        message = (
                            ("Minecraft stopped during mod dependency resolution." if stopped
                             else "Minecraft failed during mod dependency resolution.")
                            + missing
                            + (" Startup ended before world creation." if not preparing else "")
                        )
                        if not stopped:
                            message += " Process exit could not be confirmed. Use Stop to retry."
                        _record_startup_event(profile, message, phase="dependency_resolution")
                        logger.error("Startup dependency failure for %s: %s\n%s", profile.name, message, excerpt)
                        return
                    if "Done (" in scan_output:
                        state.status = ProfileStatus.RUNNING
                        db.update_runtime_state(state)
                        return
            if not read_full_chunk and not process.is_process_alive(pid, create_time):
                # The relay (group leader) is gone. If Java survived inside the
                # group, nothing is watching the console, rotation or shutdown
                # hooks — killing the orphan avoids a server that holds the game
                # port while the panel is convinced it is stopped.
                stopped = True
                if process.is_server_alive(pid, create_time):
                    logger.error("Log relay PID %d died but its process group survived; terminating the orphaned group.", pid)
                    process.send_signal(pid, create_time, signal.SIGKILL)
                    stopped = await asyncio.to_thread(process.wait_for_group_exit, pid, 5)
                    stopped = stopped or not process.is_server_alive(pid, create_time)
                state.status = ProfileStatus.CRASHED
                if stopped:
                    state.pid = None
                    state.pid_create_time = None
                db.update_runtime_state(state)
                tail = recent_output[-1200:].strip()
                message = _startup_exit_message(startup_phase, disk_exhausted)
                if not stopped:
                    message += " Process exit could not be confirmed. Use Stop to retry."
                _record_startup_event(profile, message, phase=startup_phase)
                logger.error("Minecraft exited before readiness for %s: %s", profile.name, tail or "No startup log output.")
                return
            await asyncio.sleep(0 if read_full_chunk else 0.5)

        stopped = await _terminate_starting_process(pid, create_time)
        state.status = ProfileStatus.CRASHED
        if stopped:
            state.pid = None
            state.pid_create_time = None
        db.update_runtime_state(state)
        message = (
            "Minecraft did not become ready within five minutes; startup was stopped. Check the server console."
            if stopped else
            "Minecraft did not become ready within five minutes; process exit could not be confirmed. Use Stop to retry."
        )
        if disk_exhausted:
            message = _startup_exit_message(startup_phase, disk_exhausted)
            if not stopped:
                message += " Process exit could not be confirmed. Use Stop to retry."
        _record_startup_event(profile, message, phase=startup_phase)
        logger.error("Minecraft readiness timed out for %s: %s", profile.name, recent_output[-1500:])
    except asyncio.CancelledError:
        if not _panel_shutting_down:
            stopped = await asyncio.shield(_terminate_starting_process(pid, create_time))
            state.status = ProfileStatus.STOPPED if stopped else ProfileStatus.CRASHED
            if stopped:
                state.pid = None
                state.pid_create_time = None
            db.update_runtime_state(state)
        raise


async def cancel_startup(profile_id: str) -> RuntimeState | None:
    state = db.get_runtime_state(profile_id)
    if state and state.status == ProfileStatus.STOPPED and state.pid is None and state.pid_create_time is None:
        return state
    if not state or state.status != ProfileStatus.STARTING:
        return None
    task = _startup_tasks.get(profile_id)
    if task:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        state = db.get_runtime_state(profile_id) or state
    if state.status == ProfileStatus.STARTING and state.pid and state.pid_create_time:
        stopped = await _terminate_starting_process(state.pid, state.pid_create_time)
        state.status = ProfileStatus.STOPPED if stopped else ProfileStatus.CRASHED
        if stopped:
            state.pid = None
            state.pid_create_time = None
        db.update_runtime_state(state)
    return db.get_runtime_state(profile_id)


async def stop_server(profile: Profile, state: RuntimeState) -> RuntimeState:
    """
    Graceful shutdown sequence:
    1. Try RCON 'stop' command.
    2. Wait for exit (30s).
    3. Fallback: SIGTERM.
    4. Wait for exit (15s).
    5. Fallback: SIGKILL.
    """
    if not state.pid or not state.pid_create_time:
        logger.warning("Stop called but no PID tracked.")
        state.status = ProfileStatus.STOPPED
        return state

    # FAST-FAIL: If the process (and any verified surviving server group) is already dead, skip timeouts
    if not process.is_server_alive(state.pid, state.pid_create_time):
        logger.info(f"Process {state.pid} is already dead. Marking as stopped.")
        state.status = ProfileStatus.STOPPED
        state.pid = None
        state.pid_create_time = None
        return state

    logger.info(f"Stopping server '{profile.name}' (PID: {state.pid})...")
    state.status = ProfileStatus.STOPPING

    # 1. RCON Attempt: send "stop" if the server is reachable. The JVM may
    # have received the command even when RCON then fails (response timeout,
    # dropped connection), so give it a grace window to save and exit before
    # signaling — 30s when delivery is likely, 5s when it definitely wasn't.
    command_delivered = False
    try:
        await rcon.send_command(
            host="127.0.0.1",
            port=profile.rcon_port,
            password=profile.rcon_password,
            command="stop"
        )
        command_delivered = True
        logger.info("RCON 'stop' sent. Waiting for process to exit...")
    except rcon.RCONError as e:
        command_delivered = getattr(e, "command_sent", False)
        if command_delivered:
            logger.warning(f"RCON stop failed after the command was sent: {e}. Waiting for the server to exit before signaling.")
        else:
            logger.warning(f"RCON stop failed: {e}. Waiting briefly before signaling.")

    exited = await asyncio.to_thread(process.wait_for_group_exit, state.pid, 30 if command_delivered else 5)
    if exited:
        state.status = ProfileStatus.STOPPED
        state.pid = None
        state.pid_create_time = None
        await asyncio.to_thread(backups.maybe_auto_backup, profile)
        return state

    # 2. SIGTERM Fallback
    if process.send_signal(state.pid, state.pid_create_time, signal.SIGTERM):
        logger.info("SIGTERM sent. Waiting for exit...")
        exited = await asyncio.to_thread(process.wait_for_group_exit, state.pid, 15)
        if exited:
            state.status = ProfileStatus.STOPPED
            state.pid = None
            state.pid_create_time = None
            await asyncio.to_thread(backups.maybe_auto_backup, profile)
            return state

    # 3. SIGKILL Last Resort
    logger.error("Server did not exit gracefully. Sending SIGKILL.")
    process.send_signal(state.pid, state.pid_create_time, signal.SIGKILL)
    exited = await asyncio.to_thread(process.wait_for_group_exit, state.pid, 5)
    if not exited:
        state.status = ProfileStatus.CRASHED
        return state

    state.status = ProfileStatus.CRASHED
    state.pid = None
    state.pid_create_time = None
    return state