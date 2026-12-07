"""Identify a loaded model from process arguments or its own model server."""

import json
from collections.abc import Sequence
from http.client import HTTPConnection, HTTPException
from pathlib import Path

import psutil

MODEL_RESPONSE_LIMIT = 64 * 1024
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
            return Path(model).name
        return _option(argv[1:], "--alias") or Path(model).name

    if executable == "ollama" and len(argv) > 1 and argv[1] == "runner":
        model = _option(argv[2:], *MODEL_FLAGS[executable])
        return Path(model).name if model else None

    if executable == "vllm" and len(argv) > 1 and argv[1] == "serve":
        model = _option(argv[2:], *MODEL_FLAGS[executable]) or (
            argv[2] if len(argv) > 2 and not argv[2].startswith("-") else None
        )
        return Path(model).name if model else None

    if any(arg.startswith("vllm.entrypoints.") for arg in argv):
        model = _option(argv, *MODEL_FLAGS["vllm"])
        return Path(model).name if model else None
    model = _option(argv[1:], "--model")
    if model:
        return Path(model).name or None
    short_model = _option(argv[1:], "-m")
    if short_model and ("/" in short_model or Path(short_model).suffix.lower() in {".gguf", ".safetensors", ".onnx"}):
        return Path(short_model).name or None
    # A projector is a separate file and cannot identify the served model.
    model_files = {
        Path(arg).name for index, arg in enumerate(argv[1:], start=1)
        if not arg.startswith("-") and arg.lower().endswith(".gguf")
        and argv[index - 1] not in {"--mmproj", "--draft-model", "--model-draft", "-md"}
    }
    return model_files.pop() if len(model_files) == 1 else None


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

    connection = HTTPConnection("127.0.0.1", port, timeout=0.25)
    try:
        connection.request("GET", "/v1/models")
        response = connection.getresponse()
        if response.status != 200:
            return None
        raw = response.read(MODEL_RESPONSE_LIMIT + 1)
        if len(raw) > MODEL_RESPONSE_LIMIT:
            return None
        payload = json.loads(raw)
    finally:
        connection.close()

    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, list) or len(data) != 1 or not isinstance(data[0], dict):
        return None
    model = data[0].get("id")
    if isinstance(model, str) and model.isprintable() and 0 < len(model) <= 256 and process.is_running():
        return model.strip() or None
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
        return _model_from_listener(process, int(port) if port else None)
    except (ValueError, TypeError, OverflowError, psutil.Error, OSError, HTTPException, RecursionError):
        return None
