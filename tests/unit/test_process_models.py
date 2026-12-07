"""Model labels come from recognized process arguments, not a model catalog."""

from contextlib import suppress
import os
import socket
from threading import Thread
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import psutil
import pytest

from core.process_models import (
    MODEL_PROBE_TIMEOUT,
    _cached_listener_model,
    _model_from_listener,
    model_for_pid,
    model_from_command_line,
)


INF1_Q4 = [
    "/opt/llama.cpp-new/build/bin/llama-server",
    "-m", "/opt/models/Qwen3.8-27B-UD-Q4_K_XL.gguf",
    "--mmproj", "/opt/models/mmproj-F16.gguf",
    "--alias", "qwen38-q4",
]
OLLAMA_TRUENAS = [
    "/usr/lib/ollama/llama-server",
    "--model", "/root/.ollama/models/blobs/sha256-e7b273f9636059a689e3ddcab3716e4f65abe0143ac978e46673ad0e52d09efb",
    "--port", "43961",
]


def test_inf1_llama_alias_wins_over_file():
    assert model_from_command_line(INF1_Q4) == "qwen38-q4"


def test_llama_without_alias_uses_model_file():
    assert model_from_command_line(INF1_Q4[:-2]) == "Qwen3.8-27B-UD-Q4_K_XL.gguf"


def test_truenas_ollama_runner_uses_file_name():
    assert model_from_command_line(OLLAMA_TRUENAS) == OLLAMA_TRUENAS[2].rsplit("/", 1)[-1]


def test_vllm_servers_use_model_argument():
    assert model_from_command_line(["/opt/venv/bin/vllm", "serve", "Qwen/Qwen3-8B"]) == "Qwen3-8B"
    assert model_from_command_line([
        "python", "-m", "vllm.entrypoints.openai.api_server", "--model", "Qwen/Qwen3-8B"
    ]) == "Qwen3-8B"


def test_unknown_or_incomplete_process_has_no_model():
    assert model_from_command_line(["python", "-m", "server.module"]) is None
    assert model_from_command_line(["/opt/llama-server", "--mmproj", "/tmp/projector.gguf"]) is None
    assert model_from_command_line(["/opt/llama-server", "-m", "--port", "8080"]) is None
    assert model_from_command_line(["vllm", "serve"]) is None


def test_inaccessible_process_has_no_model():
    with patch("core.process_models.psutil.Process", side_effect=psutil.AccessDenied(pid=7)):
        assert model_for_pid(7) is None


def test_model_for_pid_reads_arguments():
    process = MagicMock()
    process.cmdline.return_value = INF1_Q4
    with patch("core.process_models.psutil.Process", return_value=process):
        assert model_for_pid("696825") == "qwen38-q4"


def test_generic_model_arguments():
    assert model_from_command_line(["engine", "-m", "/tmp/weights.gguf"]) == "weights.gguf"
    assert model_from_command_line(["engine", "--model=/models/workspace"]) == "workspace"
    assert model_from_command_line(["engine", "weights.GGUF"]) == "weights.GGUF"
    assert model_from_command_line(["engine", "a.gguf", "b.gguf"]) == "a.gguf"


@pytest.mark.parametrize("argv", [
    ["driver", "--model=https://user:SYNTHETIC_SECRET@host"],
    ["driver", "--api-key", "synthetic-secret.gguf"],
    ["driver", "--lora", "adapter.gguf"],
    ["driver", "--hf-token", "synthetic-secret.gguf"],
    ["driver", "--api-key=synthetic-secret.gguf"],
    ["driver", "KEY=synthetic-secret.gguf"],
    ["driver", "--model", "/models/access_token=synthetic-secret.gguf"],
    ["driver", "--model", "/models/key=synthetic-secret/model.gguf"],
    ["driver", "--model", "/models/key%3Dsynthetic-secret.gguf"],
    ["git", "commit", "-m", "fix/SYNTHETIC_SECRET"],
    ["llama-server", "--model", "https://private-token@example.invalid/model.gguf"],
])
def test_secrets_and_adapter_arguments_never_become_model_labels(argv):
    assert model_from_command_line(argv) is None


def test_listener_fallback_checks_ownership_caches_misses_and_separates_pid_reuse():
    process = MagicMock()
    process.cmdline.return_value = ["custom-engine", "--port=8123"]
    process.create_time.return_value = 1
    process.connections.return_value = []
    response = MagicMock(status=200)
    response.read.return_value = b'{"data":[{"id":"lab/model"}]}'
    _cached_listener_model.cache_clear()
    with (
        patch("core.process_models.psutil.Process", return_value=process),
        patch("core.process_models._same_network_namespace", return_value=True),
        patch("core.process_models.HTTPConnection") as connection,
        patch("core.process_models.time.monotonic", return_value=100),
    ):
        assert model_for_pid(25) is None
        connection.assert_not_called()
        process.connections.return_value = [
            SimpleNamespace(status=psutil.CONN_LISTEN, laddr=SimpleNamespace(port=8123, ip="0.0.0.0"))
        ]
        assert model_for_pid(25) is None
        connection.assert_not_called()

        process.create_time.return_value = 2
        connection.return_value.getresponse.return_value = response
        assert model_for_pid(25) == "lab/model"
        assert model_for_pid(25) == "lab/model"
        connection.assert_called_once_with("127.0.0.1", 8123, timeout=0.25)
        connection.return_value.request.assert_called_once_with("GET", "/v1/models")


def test_listener_in_another_network_namespace_is_never_probed():
    process = MagicMock()
    process.cmdline.return_value = ["custom-engine", "--port=8123"]
    process.create_time.return_value = 3
    _cached_listener_model.cache_clear()
    with (
        patch("core.process_models.psutil.Process", return_value=process),
        patch("core.process_models._same_network_namespace", return_value=False),
        patch("core.process_models.HTTPConnection") as connection,
    ):
        assert model_for_pid(25) is None
        process.connections.assert_not_called()
        connection.assert_not_called()


@pytest.mark.parametrize("drip_headers", [True, False], ids=["headers", "body"])
def test_owned_listener_cannot_extend_deadline_with_slow_drips(drip_headers):
    body = b'{"data":[{"id":"test/model"}]}'
    headers = f"HTTP/1.0 200 OK\r\nContent-Length: {len(body)}\r\n\r\n".encode()
    requests = []
    with socket.create_server(("127.0.0.1", 0)) as listener:
        listener.settimeout(3)
        port = listener.getsockname()[1]

        def serve():
            with suppress(OSError):
                client, _ = listener.accept()
                with client:
                    client.settimeout(3)
                    request = b""
                    while b"\r\n\r\n" not in request:
                        block = client.recv(4096)
                        if not block:
                            return
                        request += block
                    requests.append(request.split(b"\r\n", 1)[0])
                    if not drip_headers:
                        client.sendall(headers)
                    for byte in headers + body if drip_headers else body:
                        client.sendall(bytes([byte]))
                        time.sleep(MODEL_PROBE_TIMEOUT / 5)

        server = Thread(target=serve)
        server.start()
        _cached_listener_model.cache_clear()
        process = psutil.Process(os.getpid())
        try:
            with patch("core.process_models._same_network_namespace", return_value=True):
                start = time.monotonic()
                model = _cached_listener_model(process.pid, process.create_time(), port, 0)
                duration = time.monotonic() - start
        finally:
            server.join(timeout=4)
    assert not server.is_alive()
    assert requests == [b"GET /v1/models HTTP/1.1"]
    assert model is None
    # The stub takes over a second without the wall timer. Leave headroom for CI.
    assert duration < 3 * MODEL_PROBE_TIMEOUT


@pytest.mark.parametrize("late", [False, True], ids=["on-time", "after-deadline"])
def test_complete_payload_is_accepted_only_before_deadline(late):
    process = MagicMock()
    process.connections.return_value = [
        SimpleNamespace(status=psutil.CONN_LISTEN, laddr=SimpleNamespace(port=8123, ip="127.0.0.1"))
    ]
    response = MagicMock(status=200)
    response.read.return_value = b'{"data":[{"id":"test/model"}]}'
    completed_at = 100 + MODEL_PROBE_TIMEOUT + (0.01 if late else -0.01)
    with (
        patch("core.process_models.HTTPConnection") as connection,
        patch("core.process_models.time.monotonic", side_effect=[100, 100, completed_at]),
    ):
        connection.return_value.getresponse.return_value = response
        assert _model_from_listener(process, 8123) == (None if late else "test/model")
