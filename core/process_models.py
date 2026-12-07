"""Identify a loaded model from process arguments or its own model server."""

import json
import os
import socket
import time
from contextlib import suppress
from functools import lru_cache
from threading import Timer
from collections.abc import Sequence
from http.client import HTTPConnection, HTTPException
from pathlib import Path

import psutil

MODEL_RESPONSE_LIMIT = 64 * 1024
MODEL_PROBE_TIMEOUT = 0.25
MODEL_PROBE_CACHE_SECONDS = 30
MODEL_FILE_EXTENSIONS = {".gguf", ".safetensors", ".onnx"}
MODEL_FLAGS = {
    "llama-server": ("-m", "--model"),
    "ollama": ("--model",),
    "vllm": ("--model",),
}


def _option(args: Sequence[str], *names: str) -> str | None:
    for index, arg in enumerate(args):
        if arg in names and index + 1 < len(args) and args[index + 1] and not args[index + 1].startswith("-"):
            return args[index + 1]
        for name in names:
            if arg.startswith(f"{name}=") and arg[len(name) + 1 :]:
                return arg[len(name) + 1 :]
    return None


def model_from_command_line(argv: list[str] | tuple[str, ...]) -> str | None:
    """Return an explicit model name or model filename from the command line."""
    if not argv or not all(isinstance(arg, str) for arg in argv):
        return None

    executable = Path(argv[0]).name
    if executable == "llama-server":
        model = _option(argv[1:], *MODEL_FLAGS[executable])
        if not model:
            return None
        if "/ollama/" in argv[0]:
            return _model_basename(model)
        return _safe_model_name(_option(argv[1:], "--alias")) or _model_basename(model)

    if executable == "ollama" and len(argv) > 1 and argv[1] == "runner":
        model = _option(argv[2:], *MODEL_FLAGS[executable])
        return _model_basename(model)

    if executable == "vllm" and len(argv) > 1 and argv[1] == "serve":
        model = _option(argv[2:], *MODEL_FLAGS[executable]) or (
            argv[2] if len(argv) > 2 and not argv[2].startswith("-") else None
        )
        return _model_basename(model)

    if any(arg.startswith("vllm.entrypoints.") for arg in argv):
        model = _option(argv, *MODEL_FLAGS["vllm"])
        return _model_basename(model)
    model = _option(argv[1:], "--model")
    if model:
        return _model_basename(model)
    short_model = _option(argv[1:], "-m")
    if short_model and Path(short_model).suffix.lower() in MODEL_FILE_EXTENSIONS:
        return _model_basename(short_model)
    if len(argv) > 1 and not argv[1].startswith("-") and Path(argv[1]).suffix.lower() == ".gguf":
        return _model_basename(argv[1])
    return None


def _safe_model_name(name: str | None) -> str | None:
    if not name or not name.isprintable() or len(name) > 1024 or any(
        delimiter in name for delimiter in ("://", "@", "?", "#", "=", "%")
    ):
        return None
    return name.strip() or None


def _model_basename(value: str | None) -> str | None:
    safe_value = _safe_model_name(value)
    return (Path(safe_value).name or None) if safe_value else None


def _same_network_namespace(pid: int) -> bool:
    local = os.stat("/proc/self/ns/net")
    peer = os.stat(f"/proc/{pid}/ns/net")
    return (local.st_dev, local.st_ino) == (peer.st_dev, peer.st_ino)


def _close_at_deadline(sock: socket.socket) -> None:
    with suppress(OSError):
        sock.shutdown(socket.SHUT_RDWR)


def _model_from_listener(process: psutil.Process, requested_port: int | None) -> str | None:
    local_ports = {
        connection.laddr.port
        for connection in process.connections(kind="tcp4")
        if connection.status == psutil.CONN_LISTEN
        and connection.laddr
        and connection.laddr.ip in {"127.0.0.1", "0.0.0.0"}
    }
    if requested_port is not None:
        local_ports.intersection_update({requested_port})
    if len(local_ports) != 1 or not process.is_running():
        return None
    port = local_ports.pop()

    connection = HTTPConnection("127.0.0.1", port, timeout=MODEL_PROBE_TIMEOUT)
    deadline = time.monotonic() + MODEL_PROBE_TIMEOUT
    timeout = None
    try:
        connection.connect()
        timeout = Timer(max(0, deadline - time.monotonic()), _close_at_deadline, args=(connection.sock,))
        timeout.daemon = True
        timeout.start()
        connection.request("GET", "/v1/models")
        response = connection.getresponse()
        if response.status != 200:
            return None
        raw = response.read(MODEL_RESPONSE_LIMIT + 1)
        if len(raw) > MODEL_RESPONSE_LIMIT:
            return None
        payload = json.loads(raw)
    finally:
        if timeout is not None:
            timeout.cancel()
        connection.close()

    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, list) or len(data) != 1 or not isinstance(data[0], dict):
        return None
    model = data[0].get("id")
    if isinstance(model, str) and len(model) <= 256 and process.is_running() and time.monotonic() <= deadline:
        return _safe_model_name(model)
    return None


@lru_cache(maxsize=256)
def _cached_listener_model(pid: int, created_at: float, port: int | None, _cache_window: int) -> str | None:
    try:
        process = psutil.Process(pid)
        if process.create_time() != created_at or not _same_network_namespace(pid):
            return None
        return _model_from_listener(process, port)
    except (ValueError, TypeError, OverflowError, psutil.Error, OSError, HTTPException, RecursionError):
        return None


def model_for_pid(pid: int | str) -> str | None:
    """Read arguments first, then try the process's unambiguous local listener."""
    try:
        process = psutil.Process(int(pid))
        argv = process.cmdline()
        model = model_from_command_line(argv)
        if model:
            return model
        port = _option(argv[1:], "--port")
        window = int(time.monotonic() // MODEL_PROBE_CACHE_SECONDS)
        return _cached_listener_model(int(pid), process.create_time(), int(port) if port else None, window)
    except (ValueError, TypeError, OverflowError, psutil.Error, OSError, HTTPException, RecursionError):
        return None
