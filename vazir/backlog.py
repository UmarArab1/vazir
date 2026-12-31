"""Автономный пакетный решатель тикетов из папки .ai/tickets/ (vazir backlog)."""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Tuple

from vazir.agent.loop import AgentLoop, AgentState
from vazir.agent.router import LLMMessage, ModelRouter, RouterError
from vazir.core.config import VazirConfig
from vazir.core.security import is_secret
from vazir.tools.lsp import LSPManager
from vazir.ui import VazirUI


@dataclass
class TicketResult:
    """Результат обработки одного файла тикета."""

    filename: str
    branch: str
    ok: bool
    summary: str
    steps: int = 0
    cost_usd: float = 0.0


def _git(root: Path, *args: str) -> Tuple[bool, str]:
    try:
        res = subprocess.run(
            ["git", *args],
            cwd=root,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc)
    out = ((res.stdout or "") + ("\n" + res.stderr if res.stderr else "")).strip()
    return (res.returncode == 0), out


def _slugify(name: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9._-]+", "-", name.strip().lower()).strip("-._")
    return slug[:48] or "ticket"


def _unique_branch_name(root: Path, base_slug: str) -> str:
    candidate = f"vazir/{base_slug}"
    ok, _ = _git(root, "rev-parse", "--verify", "--quiet", candidate)
    if not ok:
        return candidate
    for idx in range(2, 100):
        nxt = f"vazir/{base_slug}-{idx}"
        exists, _ = _git(root, "rev-parse", "--verify", "--quiet", nxt)
        if not exists:
            return nxt
    return f"vazir/{base_slug}-run"


def _list_tickets(ticket_root: Path) -> List[Path]:
    if not ticket_root.is_dir():
        return []
    files = [
        p for p in ticket_root.iterdir()
        if p.is_file() and p.suffix.lower() in (".md", ".txt") and not p.name.startswith(".")
    ]
    files.sort(key=lambda p: p.name.lower())
    return files


def _current_branch(root: Path) -> Optional[str]:
    ok, out = _git(root, "rev-parse", "--abbrev-ref", "HEAD")
    if not ok or not out:
        return None
    name = out.splitlines()[0].strip()
    return None if name == "HEAD" else name


def _has_changes(root: Path) -> bool:
    ok, out = _git(root, "status", "--porcelain")
    return ok and bool(out.strip())


def run_backlog(
    root: Path,
    cfg: VazirConfig,
    router: ModelRouter,
    lsp: LSPManager,
    loop: AgentLoop,
    ui: VazirUI,
    *,
    tickets_dir: str = ".ai/tickets",
) -> int:
    """Последовательно решает тикеты из папки: ветка -> цикл -> тесты -> коммит -> удаление."""
    ticket_root = (root / tickets_dir).resolve()
    tickets = _list_tickets(ticket_root)
    if not tickets:
        ui.show_info(f"Тикеты не найдены в {tickets_dir}.")
        return 0

    ok_repo, repo_msg = _git(root, "rev-parse", "--is-inside-work-tree")
    if not ok_repo or repo_msg.strip().lower() != "true":
        ui.show_error("vazir backlog требует git-репозиторий.")
        return 1

    base_branch = _current_branch(root)
    if not base_branch:
        ui.show_error("Не удалось определить текущую git-ветку (detached HEAD).")
        return 1

    results: List[TicketResult] = []
    try:
        for ticket_path in tickets:
            rel_ticket = ticket_path.relative_to(root).as_posix() if ticket_path.is_relative_to(root) else str(ticket_path)
            try:
                ticket_text = ticket_path.read_text(encoding="utf-8", errors="replace").strip()
            except OSError as exc:
                ui.show_error(f"Не удалось прочитать тикет {rel_ticket}: {exc}")
                results.append(TicketResult(ticket_path.name, "", False, str(exc)))
                break

            if not ticket_text:
                ui.show_warning(f"Тикет {ticket_path.name} пуст — пропуск.")
                continue

            branch = _unique_branch_name(root, _slugify(ticket_path.stem))
            ok_br, br_out = _git(root, "checkout", "-b", branch)
            if not ok_br:
                ui.show_error(f"Не удалось создать ветку {branch}: {br_out}")
                results.append(TicketResult(ticket_path.name, branch, False, br_out))
                break

            ui.show_info(f"\n=== Тикет: {ticket_path.name} (ветка {branch}) ===")
            prompt = (
                f"[AUTONOMOUS TICKET: {ticket_path.name}]\n"
                f"Ты работаешь в отдельной ветке git `{branch}`.\n"
                "Выполни полный цикл разработки для требований ниже:\n"
                "1. Разведка затронутых файлов.\n"
                "2. Минимальные точечные правки (apply_patch / write_file).\n"
                "3. Проверка LSP-диагностики и запуск релевантных тестов.\n"
                "4. Краткий отчёт о внесённых изменениях (git commit сделает раннер).\n\n"
                f"--- ТРЕБОВАНИЯ ---\n{ticket_text}\n"
            )
            state = AgentState(
                messages=[LLMMessage(role="system", content=loop._build_system_prompt())],
                prompt_mode=cfg.prompts.active_prompt,
            )
            try:
                answer, state = loop.run(prompt, state=state)
            except RouterError as exc:
                ui.show_error(f"Ошибка модели при обработке {ticket_path.name}: {exc}")
                results.append(TicketResult(ticket_path.name, branch, False, str(exc), state.last_steps, state.last_cost_usd))
                break
            except KeyboardInterrupt:
                ui.show_warning(f"Обработка {ticket_path.name} прервана (Ctrl+C). Тикет сохранён.")
                return 130

            # Финальная проверка, если настроена verification_commands и были изменения.
            if cfg.project.verification_commands and state.modified_files:
                v_ok, v_out = loop.run_verification()
                if not v_ok:
                    ui.show_error(
                        f"Проверка (verification_commands) не прошла для {ticket_path.name}. "
                        f"Тикет сохранён, незакоммиченные изменения остались в ветке {branch}.\n{v_out[:500]}"
                    )
                    results.append(TicketResult(ticket_path.name, branch, False, "verification failed", state.last_steps, state.last_cost_usd))
                    break

            if "[Verification failed" in answer:
                ui.show_error(f"Верификация не прошла для {ticket_path.name}. Тикет сохранён в ветке {branch}.")
                results.append(TicketResult(ticket_path.name, branch, False, "verification failed", state.last_steps, state.last_cost_usd))
                break

            # Индексируем только отслеживаемые правки и файлы, явно изменённые агентом (без случайных untracked и секретов).
            ok_upd, upd_out = _git(root, "add", "-u")
            if not ok_upd:
                ui.show_error(f"git add -u не удался: {upd_out}")
                results.append(TicketResult(ticket_path.name, branch, False, upd_out, state.last_steps, state.last_cost_usd))
                break

            new_files = [
                rel for rel in dict.fromkeys(state.modified_files)
                if (root / rel).is_file() and not is_secret(root / rel)
            ]
            if new_files:
                ok_new, new_out = _git(root, "add", "--", *new_files)
                if not ok_new:
                    ui.show_error(f"git add новых файлов не удался: {new_out}")
                    results.append(TicketResult(ticket_path.name, branch, False, new_out, state.last_steps, state.last_cost_usd))
                    break

            ticket_tracked, _ = _git(root, "ls-files", "--error-unmatch", "--", rel_ticket)
            ticket_removed = False
            ticket_backup = ticket_path.read_text(encoding="utf-8", errors="replace") if ticket_path.exists() else None
            try:
                if ticket_tracked:
                    ok_rm, rm_out = _git(root, "rm", "--quiet", "--", rel_ticket)
                    ticket_removed = ok_rm
                    if not ok_rm:
                        ui.show_warning(f"Не удалось выполнить git rm {rel_ticket}: {rm_out}")
                elif ticket_path.exists():
                    ticket_path.unlink()
                    ticket_removed = True
            except OSError as exc:
                ui.show_warning(f"Не удалось удалить файл тикета {rel_ticket}: {exc}")

            ok_staged, _ = _git(root, "diff", "--cached", "--quiet")
            has_staged = not ok_staged
            if has_staged:
                first_line = next((ln.strip().lstrip("#").strip() for ln in ticket_text.splitlines() if ln.strip()), ticket_path.stem)
                commit_msg = f"chore(backlog): {first_line[:60]}"
                ok_cm, cm_out = _git(root, "commit", "-m", commit_msg)
                if not ok_cm:
                    if ticket_removed and ticket_backup is not None and not ticket_path.exists():
                        try:
                            ticket_path.write_text(ticket_backup, encoding="utf-8")
                        except OSError:
                            pass
                    ui.show_error(f"git commit не удался: {cm_out}")
                    results.append(TicketResult(ticket_path.name, branch, False, cm_out, state.last_steps, state.last_cost_usd))
                    break
                ui.show_info(f"Коммит создан в {branch}: {commit_msg}")
            else:
                ui.show_warning(f"По тикету {ticket_path.name} не осталось изменений для коммита.")

            results.append(TicketResult(ticket_path.name, branch, True, "committed", state.last_steps, state.last_cost_usd))

            ok_back, back_out = _git(root, "checkout", base_branch)
            if not ok_back:
                ui.show_warning(f"Не удалось вернуться на базовую ветку {base_branch}: {back_out}")
                break
    finally:
        lsp.close_all()
        loop.bg_tasks.stop_all()
        loop.mcp.close_all()

    done = sum(1 for r in results if r.ok)
    ui.show_info(f"\nИтог backlog: выполнено {done}/{len(results)} тикетов.")
    for r in results:
        mark = "✓" if r.ok else "✗"
        ui.show_info(f"  {mark} {r.filename} -> {r.branch or '—'} ({r.summary}, шагов={r.steps}, ${r.cost_usd:.4f})")
    return 0 if results and all(r.ok for r in results) else 1
