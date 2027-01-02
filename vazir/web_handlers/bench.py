"""REST-обработчики /api/bench/* и фоновый прогон бенчмарка."""

from __future__ import annotations

import threading
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, Dict, Optional, Tuple

from vazir.agent.router import ModelRouter
from vazir.bench.metrics import load_bench_history
from vazir.bench.runner import BenchmarkRunner
from vazir.bench.suites import list_available_suites

if TYPE_CHECKING:
    from vazir.web import WebAppState

_lock = threading.Lock()
_job: Dict[str, Any] = {"running": False, "model": "", "task": "", "done": 0, "total": 0, "error": ""}
_runner: Optional[BenchmarkRunner] = None


def handle_get(app: "WebAppState", path: str) -> Tuple[int, Dict[str, Any]]:
    if path == "/api/bench/status":
        return HTTPStatus.OK, {"ok": True, **_job}
    if path == "/api/bench/leaderboard":
        return HTTPStatus.OK, {"ok": True, "runs": load_bench_history(app.root)}
    if path == "/api/bench/suites":
        return HTTPStatus.OK, {
            "ok": True,
            "suites": list_available_suites(app.root),
            "models": [m.name for m in app.router.models if m.enabled],
        }
    return HTTPStatus.NOT_FOUND, {"ok": False, "error": "Unknown API endpoint"}


def handle_post(app: "WebAppState", path: str, data: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
    global _runner
    if path == "/api/bench/stop":
        if _runner is not None:
            _runner.cancel()
        return HTTPStatus.OK, {"ok": True}
    if path != "/api/bench/run":
        return HTTPStatus.NOT_FOUND, {"ok": False, "error": "Unknown API endpoint"}

    compare = data.get("compare_with")
    names = [data.get("model"), *(compare if isinstance(compare, list) else [])]
    models = [str(n) for n in names if n] or [None]
    suite = str(data.get("suite") or app.cfg.bench.suite)
    with _lock:
        if _job["running"]:
            return HTTPStatus.CONFLICT, {"ok": False, "error": "Бенчмарк уже выполняется"}
        # Отдельный роутер: прогон не должен менять модель в чате
        runner = BenchmarkRunner(app.cfg, ModelRouter(app.router.models), app.root, dry_run=bool(data.get("dry_run")))
        _runner = runner
        _job.update(running=True, model="", task="", done=0, total=0, error="")

    def worker() -> None:
        try:
            for name in models:
                if runner.cancelled:
                    break

                def progress(idx: int, total: int, task_id: str, model: str = name or "auto") -> None:
                    _job.update(model=model, task=task_id, done=idx - 1, total=total)
                    app.broadcast("bench", dict(_job))

                if not runner.run_suite(suite, name, on_progress=progress).total_tasks and not runner.cancelled:
                    _job["error"] = f"Набор '{suite}' пуст или не найден"
        except Exception as e:
            _job["error"] = str(e)
        finally:
            _job["running"] = False
            app.broadcast("bench", dict(_job))

    threading.Thread(target=worker, daemon=True).start()
    return HTTPStatus.ACCEPTED, {"ok": True}
