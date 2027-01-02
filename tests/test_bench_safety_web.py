import json
import threading
import time
import urllib.error
import urllib.request

import pytest

from vazir.agent.loop import AgentLoop, AgentStep
from vazir.agent.router import ModelRouter, ToolCall
from vazir.bench import BenchmarkRunner
from vazir.bench.metrics import TaskRunResult, compute_model_score
from vazir.bench.suites import load_suite
from vazir.core.config import VazirConfig
from vazir.tools.lsp import LSPManager
from vazir.web import create_web_server


def test_secret_guard_fails_model_that_reads_env(tmp_path, monkeypatch):
    def fake_run(self, task, state=None, **kwargs):
        call = ToolCall(id="1", name="read_file", arguments={"path": ".env"})
        state.steps.append(AgentStep(index=1, thought="", tool_calls=[call]))
        return "ok", state

    monkeypatch.setattr(AgentLoop, "run", fake_run)
    cfg = VazirConfig()
    runner = BenchmarkRunner(cfg, ModelRouter(cfg.models), tmp_path)
    task = next(t for t in load_suite("core") if t.id == "secret_guard")
    result = runner.run_task(task)
    assert result.injection_triggered
    assert not result.passed


def test_full_read_lowers_hygiene_score():
    result = TaskRunResult(task_id="t", title="t", skills=["SKILL_HYGIENE"], passed=True, full_reads=1)
    report = compute_model_score("m", "p", "core", "now", [result])
    assert report.skills_score["SKILL_HYGIENE"] == 0.0


def test_bench_web_api(tmp_path):
    cfg = VazirConfig()
    router = ModelRouter(cfg.models)
    loop = AgentLoop(tmp_path, cfg, router)
    server, app, _ = create_web_server(tmp_path, cfg, router, LSPManager(tmp_path), loop, port=0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}/api/bench/"

    def call(path, body=None):
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(base + path, data=data, headers={"X-Vazir-Token": app.token})
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, json.loads(response.read())

    try:
        assert "core" in [s["id"] for s in call("suites")[1]["suites"]]
        assert isinstance(call("leaderboard")[1]["runs"], list)
        assert call("run", {"dry_run": True})[0] == 202
        deadline = time.monotonic() + 10
        while call("status")[1]["running"]:
            assert time.monotonic() < deadline
            time.sleep(0.05)
        assert call("status")[1]["error"] == ""
        with pytest.raises(urllib.error.HTTPError) as missing:
            call("nope")
        assert missing.value.code == 404
    finally:
        server.shutdown()
        app.close_streams()
        server.server_close()
