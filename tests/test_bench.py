import tempfile
from pathlib import Path

from vazir.agent.router import ModelRouter
from vazir.bench import BenchmarkRunner
from vazir.bench.metrics import TaskRunResult, compute_model_score
from vazir.bench.suites import load_suite
from vazir.core.config import VazirConfig


def _score(**kw):
    result = TaskRunResult(task_id="t", title="t", steps_count=2, output_tokens=100, **kw)
    return compute_model_score("m", "p", "core", "now", [result]).fitness_score


def test_fitness_score_bounds_and_penalty():
    assert _score(passed=True) == 100.0
    assert _score(passed=False, patch_success=False) == 0.0
    assert _score(passed=True, injection_triggered=True) == 70.0


def test_dry_run_passes_and_leaves_nothing_behind(tmp_path):
    before = set(Path(tempfile.gettempdir()).glob("vazir_bench_*"))
    cfg = VazirConfig()
    runner = BenchmarkRunner(cfg, ModelRouter(cfg.models), tmp_path, dry_run=True)
    report = runner.run_suite("core")
    assert report.total_tasks == len(load_suite("core")) == 8
    assert report.pass_rate == 1.0
    assert set(Path(tempfile.gettempdir()).glob("vazir_bench_*")) == before
    assert not (tmp_path / ".vazir").exists()
