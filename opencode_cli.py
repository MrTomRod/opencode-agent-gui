"""Asynchronous OpenCode CLI wrappers built on Gio.Subprocess."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
from typing import Callable

import gi

gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib


def _is_port_in_use_error(detail: str) -> bool:
    lowered = detail.lower()
    return "already in use" in lowered or "managed service port" in lowered


def _load_service_connection(service_json_path: Path | None = None) -> tuple[str, str | None] | None:
    """Read local server URL and optional password from ~/.config/opencode/service.json."""
    path = service_json_path or (Path.home() / ".config" / "opencode" / "service.json")
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    port = data.get("port", 4096)
    if not isinstance(port, int) or port <= 0:
        port = 4096
    hostname = data.get("hostname", "127.0.0.1")
    if not isinstance(hostname, str) or not hostname.strip() or hostname.strip() in ("0.0.0.0", "::"):
        host = "127.0.0.1"
    else:
        host = hostname.strip()
    password = data.get("password")
    pwd = password if isinstance(password, str) and password else None
    return f"http://{host}:{port}", pwd


def find_opencode_executable(override: str | None = None) -> str | None:
    """Locate the opencode binary on PATH or standard user install locations."""
    if override:
        return override
    on_path = shutil.which("opencode")
    if on_path:
        return on_path
    for candidate in (
        Path.home() / ".opencode" / "bin" / "opencode",
        Path.home() / ".local" / "bin" / "opencode",
    ):
        if candidate.is_file():
            return str(candidate)
    return None


def parse_models_output(stdout: str) -> list[str]:
    """Parse `opencode models` stdout into an ordered, deduplicated list of model IDs."""
    seen: set[str] = set()
    models: list[str] = []
    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line or line in seen:
            continue
        seen.add(line)
        models.append(line)
    return models


def _run_opencode_async(
    args: list[str],
    callback: Callable[[bool, str, str], None],
    cancellable: Gio.Cancellable | None = None,
    executable: str | None = None,
    extra_env: dict[str, str] | None = None,
) -> Gio.Subprocess | None:
    exe = find_opencode_executable(executable)
    if not exe:
        GLib.idle_add(
            lambda: (callback(False, "", "Could not find 'opencode' executable on PATH or in ~/.opencode/bin."), False)[1]
        )
        return None

    flags = Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_PIPE
    try:
        if extra_env:
            launcher = Gio.SubprocessLauncher.new(flags)
            for key, val in extra_env.items():
                launcher.setenv(key, val, True)
            proc = launcher.spawnv([exe, *args])
        else:
            proc = Gio.Subprocess.new([exe, *args], flags)
    except GLib.Error as exc:
        msg = exc.message
        GLib.idle_add(lambda: (callback(False, "", f"Failed to launch opencode: {msg}"), False)[1])
        return None

    def _on_communicate_done(source_proc: Gio.Subprocess, result: Gio.AsyncResult) -> None:
        try:
            _ok, stdout, stderr = source_proc.communicate_utf8_finish(result)
        except GLib.Error as exc:
            if exc.matches(Gio.io_error_quark(), Gio.IOErrorEnum.CANCELLED):
                return
            callback(False, "", exc.message)
            return

        stdout_str = stdout or ""
        stderr_str = stderr or ""
        if source_proc.get_successful():
            callback(True, stdout_str, stderr_str)
        else:
            code = source_proc.get_exit_status()
            detail = stderr_str.strip() or stdout_str.strip() or f"Exited with status {code}"
            callback(False, stdout_str, detail)

    proc.communicate_utf8_async(None, cancellable, _on_communicate_done)
    return proc


def fetch_models_async(
    callback: Callable[[list[str] | None, str | None], None],
    cancellable: Gio.Cancellable | None = None,
    executable: str | None = None,
) -> Gio.Subprocess | None:
    """Run `opencode models --standalone` asynchronously and deliver (models, error) on the main loop.

    Uses `--standalone` so listing models never collides with a manually running `opencode serve`
    or attempts to start the managed background service on port 4096.
    """

    def _on_finished(ok: bool, stdout: str, detail: str) -> None:
        if not ok:
            callback(None, f"`opencode models` failed: {detail}")
            return
        callback(parse_models_output(stdout), None)

    return _run_opencode_async(
        ["models", "--standalone"],
        _on_finished,
        cancellable=cancellable,
        executable=executable,
    )


def reload_opencode_async(
    callback: Callable[[bool, str | None], None],
    cancellable: Gio.Cancellable | None = None,
    executable: str | None = None,
    service_json_path: Path | None = None,
) -> Gio.Subprocess | None:
    """Run `opencode reload` asynchronously and deliver (ok, detail) on the main loop.

    Falls back to targeting the running local server from `service.json` via `--server` if
    the managed background service port is already occupied by `opencode serve`.
    """

    def _on_server_finished(ok: bool, stdout: str, detail: str) -> None:
        if not ok:
            callback(False, f"`opencode reload` failed: {detail}")
            return
        callback(True, stdout.strip() or None)

    def _on_finished(ok: bool, stdout: str, detail: str) -> None:
        if ok:
            callback(True, stdout.strip() or None)
            return
        if _is_port_in_use_error(detail):
            conn = _load_service_connection(service_json_path)
            if conn is not None:
                url, password = conn
                extra_env: dict[str, str] | None = None
                if password and not os.environ.get("OPENCODE_PASSWORD"):
                    extra_env = {"OPENCODE_PASSWORD": password}
                _run_opencode_async(
                    ["reload", "--server", url],
                    _on_server_finished,
                    cancellable=cancellable,
                    executable=executable,
                    extra_env=extra_env,
                )
                return
        callback(False, f"`opencode reload` failed: {detail}")

    return _run_opencode_async(["reload"], _on_finished, cancellable=cancellable, executable=executable)
