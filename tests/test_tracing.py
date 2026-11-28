"""Tests for src/tracing.py (plan item 0.7 and the Phase 0 review fixes)."""
import importlib
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from src import tracing

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def _reset_tracing():
    tracing.shutdown_tracing()
    yield
    tracing.shutdown_tracing()


@pytest.fixture
def otlp_401_endpoint():
    """A local OTLP/HTTP endpoint that rejects every export with 401 (like Phoenix with login on)."""

    class Reject(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            self.send_response(401)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Reject)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}/v1/traces"
    server.shutdown()


def _run(args, extra_env):
    env = dict(os.environ, PYTHONIOENCODING="utf-8", **extra_env)
    return subprocess.run([sys.executable, *args], cwd=ROOT, env=env,
                          capture_output=True, text=True, timeout=60)


def test_content_capture_is_opt_in(monkeypatch):
    import src.config as config

    try:
        monkeypatch.delenv("PAPERPILOT_TRACE_CONTENT", raising=False)
        monkeypatch.setenv("PAPERPILOT_TRACING", "1")  # turning tracing on must not turn content on
        assert importlib.reload(config).TRACE_CAPTURE_CONTENT is False
        monkeypatch.setenv("PAPERPILOT_TRACE_CONTENT", "1")
        assert importlib.reload(config).TRACE_CAPTURE_CONTENT is True
    finally:
        monkeypatch.undo()
        importlib.reload(config)


def test_disabled_gives_noop_tracer():
    assert tracing.init_tracing(enabled=False) is False
    with tracing.get_tracer("t").start_as_current_span("s") as span:
        assert not span.is_recording()


def test_disabled_ignores_host_provider():
    # Run in a subprocess: installing a global provider is permanent for a process.
    code = (
        "from opentelemetry import trace\n"
        "from opentelemetry.sdk.trace import TracerProvider\n"
        "trace.set_tracer_provider(TracerProvider())\n"
        "from src.tracing import init_tracing, get_tracer\n"
        "assert init_tracing(enabled=False) is False\n"
        "with get_tracer('t').start_as_current_span('s') as s:\n"
        "    print('RECORDING' if s.is_recording() else 'NOOP')\n"
    )
    out = _run(["-c", code], {})
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "NOOP"


def test_enabled_records_and_counts_exports():
    assert tracing.init_tracing(enabled=True, exporter="console") is True
    with tracing.get_tracer("t").start_as_current_span("s") as span:
        assert span.is_recording()
    report = tracing.flush()
    assert report["exported"] == 1 and report["failed"] == 0


def test_export_failure_is_reported(otlp_401_endpoint):
    assert tracing.init_tracing(enabled=True, exporter="otlp", endpoint=otlp_401_endpoint)
    with tracing.get_tracer("t").start_as_current_span("s"):
        pass
    report = tracing.flush()
    assert report["failed"] == 1 and report["exported"] == 0
    assert report["last_error"]


def test_smoke_script_fails_when_export_fails(otlp_401_endpoint):
    out = _run(["-m", "scripts.smoke_tracing"], {"OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": otlp_401_endpoint})
    assert out.returncode == 2, out.stdout + out.stderr
    assert "FAILED" in out.stdout


def test_smoke_script_import_has_no_side_effects():
    out = _run(["-c", "import scripts.smoke_tracing; print('IMPORTED')"], {})
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "IMPORTED"
