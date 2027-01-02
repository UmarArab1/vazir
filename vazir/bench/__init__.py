"""Vazir-Bench: бенчмарк пригодности моделей к роли coding-агента."""

from vazir.bench.metrics import TaskRunResult as BenchResult
from vazir.bench.runner import BenchmarkRunner

__all__ = ["BenchmarkRunner", "BenchResult"]
