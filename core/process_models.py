"""Identify a loaded model from process arguments or its own model server."""

import hashlib
import json
import math
import os
import re
import socket
import time
from collections.abc import Sequence
from contextlib import suppress
from functools import lru_cache
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from threading import Timer
from urllib import error, request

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
OLLAMA_MODEL_LAYER = "application/vnd.ollama.image.model"
OLLAMA_BLOB = re.compile(r"sha256-([0-9a-f]{64})\Z")
MAX_MANIFEST_BYTES = 1024 * 1024
MAX_MANIFEST_FILES = 512
MAX_RUNNING_BYTES = 1024 * 1024
DEFAULT_OLLAMA_API = "http://127.0.0.1:11434"
MAX_VRAM_ERROR_RATIO = 0.25
MIN_RUNNER_UP_GAP_RATIO = 0.10


def _option(args: Sequence[str], *names: str) -> str | None:
    for index, arg in enumerate(args):
        if arg in names and index + 1 < len(args) and args[index + 1] and not args[index + 1].startswith("-"):
            return args[index + 1]
        for name in names:
            if arg.startswith(f"{name}=") and arg[len(name) + 1 :]:
                return arg[len(name) + 1 :]
    return None


def _manifest_name(root: Path, path: Path) -> str | None:
    parts = path.relative_to(root).parts
    if len(parts) != 4:
        return None
    registry, namespace, name, tag = parts
    if not all(parts):
        return None
    if registry == "registry.ollama.ai" and namespace == "library":
        return f"{name}:{tag}"
    return f"{registry}/{namespace}/{name}:{tag}"


@lru_cache(maxsize=128)
def _matching_manifests(root_name: str, blob_digest: str, time_slot: int) -> tuple[tuple[str, str], ...]:
    root = Path(root_name)
    if not root.is_dir():
        return ()
    matches = []
    try:
        paths = root.rglob("*")
        for index, path in enumerate(paths):
            if index >= MAX_MANIFEST_FILES:
                break
            try:
                if path.is_symlink() or not path.is_file():
                    continue
                name = _manifest_name(root, path)
                if not name or path.stat().st_size > MAX_MANIFEST_BYTES:
                    continue
                with path.open("rb") as handle:
                    raw = handle.read(MAX_MANIFEST_BYTES + 1)
                if len(raw) > MAX_MANIFEST_BYTES:
                    continue
                manifest = json.loads(raw)
                if not isinstance(manifest, dict) or not isinstance(manifest.get("layers"), list):
                    continue
                if any(isinstance(layer, dict) and layer.get("mediaType") == OLLAMA_MODEL_LAYER
                       and layer.get("digest") == blob_digest for layer in manifest["layers"]):
                    matches.append((name, hashlib.sha256(raw).hexdigest()))
            except (OSError, ValueError, TypeError, json.JSONDecodeError):
                continue
    except (OSError, ValueError):
        return tuple(sorted(matches))
    return tuple(sorted(matches))


@lru_cache(maxsize=32)
def _running_models(api_base: str, time_slot: int) -> tuple[tuple[str, str, int | None], ...]:
    endpoint = f"{api_base.rstrip('/')}/api/ps"
    try:
        call = request.Request(endpoint, headers={"Accept": "application/json"})
        with request.urlopen(call, timeout=1) as response:
            if response.status != 200:
                return ()
            raw = response.read(MAX_RUNNING_BYTES + 1)
        if len(raw) > MAX_RUNNING_BYTES:
            return ()
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            return ()
        models = payload.get("models", [])
        if not isinstance(models, list):
            return ()
        running = []
        for model in models:
            if not isinstance(model, dict):
                continue
            name, digest = model.get("name"), model.get("digest")
            if not isinstance(name, str) or not name or not isinstance(digest, str):
                continue
            vram = model.get("size_vram")
            running.append((name, digest, vram if type(vram) is int and vram > 0 else None))
        return tuple(running)
    except (error.URLError, TimeoutError, OSError, ValueError, TypeError, json.JSONDecodeError):
        return ()


def _ollama_manifest_root() -> Path:
    model_root = os.environ.get("OLLAMA_MODELS", "").strip()
    return (Path(model_root).expanduser() if model_root else Path.home() / ".ollama" / "models") / "manifests"


def _model_from_gpu_memory(
    gpu_memory_mib: float | None, running: tuple[tuple[str, str, int | None], ...]
) -> str | None:
    if gpu_memory_mib is None or not math.isfinite(gpu_memory_mib) or gpu_memory_mib <= 0:
        return None
    if len(running) < 2 or any(vram is None for _, _, vram in running):
        return None
    used_bytes = gpu_memory_mib * 1024 * 1024
    distances = sorted((abs(vram - used_bytes), name, vram) for name, _, vram in running)
    closest, runner_up = distances[:2]
    if closest[0] > closest[2] * MAX_VRAM_ERROR_RATIO:
        return None
    if runner_up[0] - closest[0] < used_bytes * MIN_RUNNER_UP_GAP_RATIO:
        return None
    return closest[1]


def _ollama_model_name(model_path: str | None, gpu_memory_mib: float | None = None) -> str | None:
    fallback = _model_basename(model_path)
    if not fallback:
        return None
    blob = OLLAMA_BLOB.fullmatch(fallback)
    if not blob:
        return fallback
    api = os.environ.get("GPU_HOT_OLLAMA_API", "").strip() or DEFAULT_OLLAMA_API
    running = _running_models(api, int(time.monotonic() // 5))
    manifests = _matching_manifests(
        str(_ollama_manifest_root()), f"sha256:{blob.group(1)}", int(time.monotonic() // 30)
    )
    manifest_digests = {digest for _, digest in manifests}
    active = {name for name, digest, _ in running if digest in manifest_digests}
    if len(active) == 1:
        return _safe_model_name(active.pop()) or fallback
    if len(manifests) == 1:
        return _safe_model_name(manifests[0][0]) or fallback
    if len(running) == 1:
        return _safe_model_name(running[0][0]) or fallback
    return _safe_model_name(_model_from_gpu_memory(gpu_memory_mib, running)) or fallback


def model_from_command_line(
    argv: list[str] | tuple[str, ...], gpu_memory_mib: float | None = None
) -> str | None:
    """Return an explicit model name or model filename from the command line."""
    if not argv or not all(isinstance(arg, str) for arg in argv):
        return None

    executable = Path(argv[0]).name
    if executable == "llama-server":
        model = _option(argv[1:], *MODEL_FLAGS[executable])
        if not model:
            return None
        if "/ollama/" in argv[0]:
            return _ollama_model_name(model, gpu_memory_mib)
        return _safe_model_name(_option(argv[1:], "--alias")) or _model_basename(model)

    if executable == "ollama" and len(argv) > 1 and argv[1] == "runner":
        model = _option(argv[2:], *MODEL_FLAGS[executable])
        return _ollama_model_name(model, gpu_memory_mib)

    if executable == "vllm" and len(argv) > 1 and argv[1] == "serve":
        model = _option(argv[2:], *MODEL_FLAGS[executable]) or (
            argv[2] if len(argv) > 2 and not argv[2].startswith("-") else None
        )
        return _vllm_model_name(model)

    if any(arg.startswith("vllm.entrypoints.") for arg in argv):
        return _vllm_model_name(_option(argv, *MODEL_FLAGS["vllm"]))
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


def _vllm_model_name(value: str | None) -> str | None:
    # vLLM also accepts repository IDs such as org/model as model arguments.
    if value and (value.startswith(("/", ".")) or value.count("/") > 1
                  or Path(value).suffix.lower() in MODEL_FILE_EXTENSIONS):
        return _model_basename(value)
    return _safe_model_name(value)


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


def model_for_pid(pid: int | str, gpu_memory_mib: float | None = None) -> str | None:
    """Read arguments first, then try the process's unambiguous local listener."""
    try:
        process = psutil.Process(int(pid))
        argv = process.cmdline()
        model = model_from_command_line(argv, gpu_memory_mib)
        if model:
            return model
        port = _option(argv[1:], "--port")
        window = int(time.monotonic() // MODEL_PROBE_CACHE_SECONDS)
        return _cached_listener_model(int(pid), process.create_time(), int(port) if port else None, window)
    except (ValueError, TypeError, OverflowError, psutil.Error, OSError, HTTPException, RecursionError):
        return None
