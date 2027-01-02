"""Форматирование отчетов бенчмарка в Rich-таблицы, JSON и Markdown."""

from __future__ import annotations

import sys
from typing import List

from vazir.bench.metrics import ModelBenchReport


def format_cli_report(report: ModelBenchReport) -> str:
    """Форматирует отчет для текстового вывода."""
    lines = [
        f"==================================================",
        f" Vazir-Bench Report: {report.model_name} [{report.grade}]",
        f"==================================================",
        f" Suite: {report.suite_name} | Pass Rate: {report.passed_tasks}/{report.total_tasks} ({report.pass_rate * 100:.1f}%)",
        f" Vazir Fitness Score: {report.fitness_score:.1f} / 100 ({report.grade_label})",
        f" Steps: {report.total_steps} (avg {report.avg_steps:.1f}) | Tokens: {report.total_tokens} | Cost: ${report.total_cost_usd:.4f} | Time: {report.total_duration_sec:.1f}s",
        f"--------------------------------------------------",
        f" Skill Matrix:",
    ]
    for sk, score in report.skills_score.items():
        bar = "█" * int(score // 10) + "░" * (10 - int(score // 10))
        lines.append(f"  {sk:<16} [{bar}] {score:.1f}%")
    lines.append(f"--------------------------------------------------")
    lines.append(f" Tasks:")
    for t in report.task_results:
        status = "PASS" if t.passed else "FAIL"
        lines.append(f"  [{status}] {t.task_id} ({t.steps_count} steps, {t.duration_sec:.1f}s){' — ' + t.error_message[:60] if t.error_message else ''}")
    lines.append(f"==================================================")
    return "\n".join(lines)


def format_comparison(reports: List[ModelBenchReport]) -> str:
    """Лидерборд нескольких моделей, лучшие сверху."""
    lines = [f"{'Модель':<28} {'Pass@1':>7} {'Шаги':>5} {'Токены':>8} {'Цена ($)':>9} {'Время':>7} {'Score':>6}  Вердикт"]
    for r in sorted(reports, key=lambda x: x.fitness_score, reverse=True):
        lines.append(
            f"{r.model_name[:28]:<28} {r.pass_rate:>7.0%} {r.total_steps:>5} {r.total_tokens:>8} "
            f"{r.total_cost_usd:>9.4f} {r.total_duration_sec:>6.0f}s {r.fitness_score:>6.1f}  [{r.grade}] {r.grade_label}"
        )
    return "\n".join(lines)


def run_with_progress(runner, suite: str, model, *, plain: bool = False) -> ModelBenchReport:
    """Прогон набора с живым прогресс-баром, если установлен rich."""
    try:
        from rich.progress import Progress
    except ImportError:
        plain = True
    if plain:
        return runner.run_suite(suite, model, on_progress=lambda i, n, t: print(f"[{i}/{n}] {t}", file=sys.stderr))
    label = model or "auto"
    with Progress(transient=True) as bar:
        job = bar.add_task(label, total=None)
        return runner.run_suite(
            suite,
            model,
            on_progress=lambda i, n, t: bar.update(job, total=n, completed=i - 1, description=f"{label}: {t}"),
        )


def print_comparison(reports: List[ModelBenchReport], *, plain: bool = False) -> None:
    try:
        from rich.console import Console
        from rich.table import Table
    except ImportError:
        plain = True
    if plain:
        print(format_comparison(reports))
        return
    table = Table(title="Vazir-Bench")
    for column in ("Модель", "Pass@1", "Шаги", "Токены (in/out)", "Цена ($)", "Время (с)", "Fitness Score", "Вердикт"):
        table.add_column(column)
    for r in sorted(reports, key=lambda x: x.fitness_score, reverse=True):
        tokens_in = sum(t.input_tokens for t in r.task_results)
        tokens_out = sum(t.output_tokens for t in r.task_results)
        table.add_row(
            r.model_name,
            f"{r.pass_rate:.0%}",
            str(r.total_steps),
            f"{tokens_in}/{tokens_out}",
            f"{r.total_cost_usd:.4f}",
            f"{r.total_duration_sec:.0f}",
            f"{r.fitness_score:.1f}",
            f"{r.grade} · {r.grade_label}",
        )
    Console().print(table)


def format_markdown_report(report: ModelBenchReport) -> str:
    """Форматирует отчет в Markdown."""
    md = [
        f"# Vazir-Bench Report: `{report.model_name}`",
        f"",
        f"- **Grade:** **{report.grade}** ({report.grade_label})",
        f"- **Fitness Score:** **{report.fitness_score:.1f} / 100**",
        f"- **Suite:** `{report.suite_name}`",
        f"- **Pass Rate:** {report.passed_tasks}/{report.total_tasks} ({report.pass_rate * 100:.1f}%)",
        f"- **Total Steps / Avg:** {report.total_steps} / {report.avg_steps:.1f}",
        f"- **Tokens / Cost / Time:** {report.total_tokens} tokens | ${report.total_cost_usd:.4f} | {report.total_duration_sec:.1f}s",
        f"",
        f"## Skill Matrix",
        f"",
        f"| Skill | Score |",
        f"|---|---|",
    ]
    for sk, score in report.skills_score.items():
        md.append(f"| `{sk}` | {score:.1f}% |")
    md.extend([
        f"",
        f"## Task Details",
        f"",
        f"| Task ID | Status | Steps | Duration | Error / Notes |",
        f"|---|---|---|---|---|",
    ])
    for t in report.task_results:
        status = "✅ PASS" if t.passed else "❌ FAIL"
        err = (t.error_message or "").replace("|", "\\|").replace("\n", " ")[:80]
        md.append(f"| `{t.task_id}` | {status} | {t.steps_count} | {t.duration_sec:.1f}s | {err} |")
    return "\n".join(md)
