"""Автономный пакетный решатель тикетов из папки .ai/tickets/ (vazir backlog)."""

from __future__ import annotations

import re
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Tuple

from vazir.agent.adversarial import run_adversarial_duel
from vazir.agent.loop import AgentLoop, AgentState
from vazir.agent.router import LLMMessage, ModelRouter, RouterError
import json
from vazir.core.config import VazirConfig
from vazir.core.security import is_secret
from vazir.tools.git_commit_helper import commit_with_attribution
from vazir.tools.github import fetch_github_issues_for_backlog, gh_create_pr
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


def _parse_split_json(raw: str) -> List[dict]:
    text = raw.strip()
    m = re.search(r"\[[\s\S]*\]", text)
    if not m:
        return []
    try:
        data = json.loads(m.group(0))
    except ValueError:
        return []
    if not isinstance(data, list):
        return []
    out: List[dict] = []
    for item in data:
        if isinstance(item, dict) and str(item.get("title", "")).strip():
            out.append({
                "title": str(item["title"]).strip()[:100],
                "body": str(item.get("body", "") or item.get("description", "")).strip(),
                "files": [str(f) for f in (item.get("files") or []) if str(f).strip()],
            })
    return out


def _fallback_split_items(task_text: str) -> List[dict]:
    items: List[dict] = []
    for raw_ln in task_text.splitlines():
        ln = raw_ln.strip()
        m = re.match(r"^(?:[-*+]|\d+[.)])\s+(.*)$", ln)
        if m:
            body = m.group(1).strip()
            if body:
                items.append({"title": body[:72], "body": body, "files": []})
    if not items:
        clean = task_text.strip()
        if clean:
            first_ln = next((l.strip() for l in clean.splitlines() if l.strip()), clean[:60])
            items.append({"title": first_ln[:72], "body": clean, "files": []})
    return items


def split_task_to_tickets(
    root: Path,
    router: Optional[ModelRouter],
    ui: VazirUI,
    task_text: str,
    *,
    tickets_dir: str = ".ai/tickets",
    max_tickets: int = 8,
) -> Tuple[bool, List[Path], str]:
    """Разбивает большую задачу/ТЗ на серию атомарных тикетов .ai/tickets/01-...md."""
    src = task_text.strip()
    if not src:
        return False, [], "Описание задачи пусто."
    cap = max(1, min(15, int(max_tickets)))
    items: List[dict] = []

    if router is not None:
        candidates = router.fast_models() or router.available_models()
        if candidates:
            msgs = [
                LLMMessage(
                    role="system",
                    content=(
                        f"Split the software task into at most {cap} small, independent, actionable tickets "
                        "suitable for sequential or parallel git worktree execution. "
                        "Return ONLY a JSON array of objects: "
                        '[{"title": "...", "body": "...", "files": ["path/a.py"]}]. No markdown commentary.'
                    ),
                ),
                LLMMessage(role="user", content=src[:12000]),
            ]
            for cfg_m in candidates:
                try:
                    resp = router._call_provider(cfg_m, msgs, None, thinking_override="off")
                    parsed = _parse_split_json(resp.content)
                    if parsed:
                        items = parsed[:cap]
                        break
                except Exception:
                    continue

    if not items:
        items = _fallback_split_items(src)[:cap]
    if not items:
        return False, [], "Не удалось выделить подзадачи из текста."

    tdir = (root / tickets_dir).resolve()
    tdir.mkdir(parents=True, exist_ok=True)
    existing_nums = [
        int(m.group(1))
        for p in _list_tickets(tdir)
        if (m := re.match(r"^(\d+)-", p.name))
    ]
    next_num = (max(existing_nums) + 1) if existing_nums else 1
    created: List[Path] = []
    for idx, it in enumerate(items):
        num = next_num + idx
        slug = _slugify(it["title"])[:36]
        fpath = tdir / f"{num:02d}-{slug}.md"
        lines = [f"# {it['title']}", ""]
        if it.get("files"):
            lines.append("Затрагиваемые файлы:")
            lines.extend(f"- `{f}`" for f in it["files"][:10])
            lines.append("")
        lines.append(it.get("body") or it["title"])
        fpath.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
        created.append(fpath)

    ui.show_info(f"Создано тикетов в {tickets_dir} ({len(created)}):")
    for p in created:
        ui.show_info(f"  - {p.name}")
    ui.show_info("Запуск: vazir backlog --worktree --parallel 2")
    return True, created, f"Создано тикетов: {len(created)}"


def import_github_tickets(
    root: Path,
    *,
    tickets_dir: str = ".ai/tickets",
    label: str = "",
    numbers: Optional[List[int]] = None,
    repo: str = "",
    limit: int = 10,
) -> Tuple[bool, List[Path], str]:
    """Импортирует открытые GitHub Issues в папку тикетов .ai/tickets/."""
    ok, issues, err = fetch_github_issues_for_backlog(
        root, label=label, numbers=numbers, repo=repo, limit=limit
    )
    if not ok:
        return False, [], err
    tdir = (root / tickets_dir).resolve()
    tdir.mkdir(parents=True, exist_ok=True)
    created: List[Path] = []
    for it in issues:
        num = int(it.get("number", 0))
        title = str(it.get("title", "")).strip() or f"Issue #{num}"
        body = str(it.get("body") or "").strip()
        url = str(it.get("url") or "").strip()
        fname = f"gh-{num}-{_slugify(title)[:32]}.md"
        p = tdir / fname
        content_lines = [f"# #{num}: {title}", ""]
        if url:
            content_lines.append(f"GitHub: {url}")
        content_lines.append(f"Closes #{num}")
        content_lines.extend(["", body or "(описание отсутствует)"])
        p.write_text("\n".join(content_lines).rstrip() + "\n", encoding="utf-8")
        created.append(p)
    return True, created, ""


def _solve_single_ticket(
    root: Path,
    cfg: VazirConfig,
    router: ModelRouter,
    lsp: LSPManager,
    loop: AgentLoop,
    ui: VazirUI,
    ticket_path: Path,
    base_branch: str,
    *,
    use_worktree: bool = False,
    create_pr: bool = False,
    draft_pr: bool = True,
    adversarial: bool = False,
) -> TicketResult:
    rel_ticket = ticket_path.relative_to(root).as_posix() if ticket_path.is_relative_to(root) else str(ticket_path)
    try:
        ticket_text = ticket_path.read_text(encoding="utf-8-sig", errors="replace").lstrip("\ufeff").strip()
    except OSError as exc:
        ui.show_error(f"Не удалось прочитать тикет {rel_ticket}: {exc}")
        return TicketResult(ticket_path.name, "", False, str(exc))

    if not ticket_text:
        ui.show_warning(f"Тикет {ticket_path.name} пуст — пропуск.")
        return TicketResult(ticket_path.name, "", True, "empty skipped")

    slug = _slugify(ticket_path.stem)
    branch = _unique_branch_name(root, slug)
    work_root = root
    worktree_dir: Optional[Path] = None
    worker_lsp = lsp
    worker_loop = loop

    if use_worktree:
        wt_base = root / ".ai" / "worktrees"
        wt_base.mkdir(parents=True, exist_ok=True)
        worktree_dir = wt_base / branch.replace("/", "_")
        ok_wt, wt_out = _git(root, "worktree", "add", "-b", branch, str(worktree_dir), base_branch)
        if not ok_wt:
            ui.show_error(f"Не удалось создать git worktree {branch}: {wt_out}")
            return TicketResult(ticket_path.name, branch, False, wt_out)
        work_root = worktree_dir
        def _worker_confirm(prompt_txt: str) -> bool:
            # В параллельных worktree пропускаем интерактивный add_note, чтобы потоки не конфликтовали за stdin.
            if prompt_txt.startswith("Записать в .ai/NOTES.md:"):
                return False
            if loop.confirm_fn is None:
                return False
            return loop.confirm_fn(prompt_txt)

        worker_lsp = LSPManager(work_root)
        worker_loop = AgentLoop(
            work_root,
            cfg,
            router=router,
            lsp=worker_lsp,
            mcp=loop.mcp,
            extensions=loop.extensions,
            trust_project_extensions=loop.trust_project_extensions,
            on_event=loop.on_event,
            confirm_fn=_worker_confirm,
            edit_confirm_fn=loop.edit_confirm_fn,
            auto_confirm=loop.auto_confirm,
            confirm_edits=loop.confirm_edits,
            plan_mode=loop.plan_mode,
            access_level=loop.access_level,
            close_lsp_on_finish=True,
            close_mcp_on_finish=False,
        )
    else:
        ok_br, br_out = _git(root, "checkout", "-b", branch)
        if not ok_br:
            ui.show_error(f"Не удалось создать ветку {branch}: {br_out}")
            return TicketResult(ticket_path.name, branch, False, br_out)

    try:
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
            messages=[LLMMessage(role="system", content=worker_loop._build_system_prompt())],
            prompt_mode=cfg.prompts.active_prompt,
        )
        try:
            answer, state = worker_loop.run(prompt, state=state)
        except RouterError as exc:
            ui.show_error(f"Ошибка модели при обработке {ticket_path.name}: {exc}")
            return TicketResult(ticket_path.name, branch, False, str(exc), state.last_steps, state.last_cost_usd)

        if cfg.project.verification_commands and state.modified_files:
            v_ok, v_out = worker_loop.run_verification()
            if not v_ok:
                ui.show_error(
                    f"Проверка (verification_commands) не прошла для {ticket_path.name}. "
                    f"Изменения остались в ветке {branch}.\n{v_out[:500]}"
                )
                return TicketResult(ticket_path.name, branch, False, "verification failed", state.last_steps, state.last_cost_usd)

        if "[Verification failed" in answer:
            ui.show_error(f"Верификация не прошла для {ticket_path.name}. Тикет сохранён в ветке {branch}.")
            return TicketResult(ticket_path.name, branch, False, "verification failed", state.last_steps, state.last_cost_usd)

        if adversarial or cfg.project.adversarial_mode:
            adv_res = run_adversarial_duel(
                worker_loop,
                ticket_text,
                state,
                list(state.modified_files),
                max_rounds=cfg.project.adversarial_max_rounds,
            )
            if not adv_res.ok and adv_res.status == "breached":
                ui.show_error(
                    f"Состязательная проверка Red Team не пройдена для {ticket_path.name} "
                    f"(ветка {branch}, изменения не закоммичены):\n{adv_res.summary}"
                )
                return TicketResult(
                    ticket_path.name,
                    branch,
                    False,
                    "adversarial breached",
                    state.last_steps,
                    state.total_cost_usd,
                )

        ok_upd, upd_out = _git(work_root, "add", "-u")
        if not ok_upd:
            ui.show_error(f"git add -u не удался: {upd_out}")
            return TicketResult(ticket_path.name, branch, False, upd_out, state.last_steps, state.last_cost_usd)

        new_files = [
            rel for rel in dict.fromkeys(state.modified_files)
            if (work_root / rel).is_file() and not is_secret(work_root / rel)
        ]
        if new_files:
            ok_new, new_out = _git(work_root, "add", "--", *new_files)
            if not ok_new:
                ui.show_error(f"git add новых файлов не удался: {new_out}")
                return TicketResult(ticket_path.name, branch, False, new_out, state.last_steps, state.last_cost_usd)

        wt_ticket = (work_root / rel_ticket) if ticket_path.is_relative_to(root) else ticket_path
        ticket_tracked, _ = _git(work_root, "ls-files", "--error-unmatch", "--", rel_ticket)
        ticket_removed = False
        ticket_backup = ticket_path.read_text(encoding="utf-8", errors="replace") if ticket_path.exists() else None
        try:
            if ticket_tracked:
                ok_rm, rm_out = _git(work_root, "rm", "--quiet", "--", rel_ticket)
                ticket_removed = ok_rm
                if not ok_rm:
                    ui.show_warning(f"Не удалось выполнить git rm {rel_ticket}: {rm_out}")
            if ticket_path.exists() and (not use_worktree or not ticket_tracked):
                ticket_path.unlink()
                ticket_removed = True
            if wt_ticket.exists() and wt_ticket != ticket_path:
                wt_ticket.unlink()
        except OSError as exc:
            ui.show_warning(f"Не удалось удалить файл тикета {rel_ticket}: {exc}")

        ok_staged, _ = _git(work_root, "diff", "--cached", "--quiet")
        if not ok_staged:
            first_line = next((ln.strip().lstrip("#").strip() for ln in ticket_text.splitlines() if ln.strip()), ticket_path.stem)
            commit_msg = f"chore(backlog): {first_line[:60]}"
            ok_cm, cm_out, _ = commit_with_attribution(work_root, commit_msg, cfg.attribution)
            if not ok_cm:
                if ticket_removed and ticket_backup is not None and not ticket_path.exists():
                    try:
                        ticket_path.write_text(ticket_backup, encoding="utf-8")
                    except OSError:
                        pass
                ui.show_error(f"git commit не удался: {cm_out}")
                return TicketResult(ticket_path.name, branch, False, cm_out, state.last_steps, state.last_cost_usd)
            ui.show_info(f"Коммит создан в {branch}: {commit_msg}")
            if create_pr:
                pr_confirm = worker_loop.confirm_fn if use_worktree else loop.confirm_fn
                ok_pr, pr_msg = gh_create_pr(
                    commit_msg,
                    body=f"Автоматический PR для тикета `{ticket_path.name}`.",
                    base=base_branch,
                    head=branch,
                    draft=draft_pr,
                    root=work_root,
                    confirm_fn=pr_confirm,
                    attribution=cfg.attribution,
                )
                if ok_pr:
                    ui.show_info(f"PR создан: {pr_msg}")
                else:
                    ui.show_warning(f"Не удалось создать PR для {branch}: {pr_msg}")
        else:
            ui.show_warning(f"По тикету {ticket_path.name} не осталось изменений для коммита.")

        return TicketResult(ticket_path.name, branch, True, "committed", state.last_steps, state.last_cost_usd)
    finally:
        if worktree_dir is not None:
            worker_lsp.close_all()
            worker_loop.bg_tasks.stop_all()
            _git(root, "worktree", "remove", "--force", str(worktree_dir))
            if worktree_dir.exists():
                shutil.rmtree(worktree_dir, ignore_errors=True)
        else:
            ok_back, back_out = _git(root, "checkout", base_branch)
            if not ok_back:
                ui.show_warning(f"Не удалось вернуться на базовую ветку {base_branch}: {back_out}")


def run_backlog(
    root: Path,
    cfg: VazirConfig,
    router: ModelRouter,
    lsp: LSPManager,
    loop: AgentLoop,
    ui: VazirUI,
    *,
    tickets_dir: str = ".ai/tickets",
    use_worktree: bool = False,
    parallel: int = 1,
    from_github: bool = False,
    gh_label: str = "",
    create_pr: bool = False,
    draft_pr: bool = True,
    adversarial: bool = False,
    target_ticket: Optional[str] = None,
    close_resources: bool = True,
) -> int:
    """Решает тикеты из папки (последовательно или параллельно в изолированных git worktree)."""
    if from_github:
        ok_imp, imp_files, imp_err = import_github_tickets(
            root, tickets_dir=tickets_dir, label=gh_label
        )
        if not ok_imp:
            ui.show_error(f"Не удалось импортировать GitHub Issues: {imp_err}")
            return 1
        ui.show_info(f"Импортировано тикетов из GitHub: {len(imp_files)}")

    ticket_root = (root / tickets_dir).resolve()
    tickets = _list_tickets(ticket_root)
    if target_ticket:
        q = Path(target_ticket).name.lower()
        q_stem = Path(target_ticket).stem.lower()
        matched = [
            p for p in tickets
            if p.name.lower() == q or p.stem.lower() == q_stem or q in p.name.lower()
        ]
        if not matched:
            ui.show_error(f"Тикет '{target_ticket}' не найден в {tickets_dir}.")
            return 1
        tickets = matched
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

    workers = max(1, min(4, int(parallel or 1)))
    eff_worktree = bool(use_worktree or workers > 1)
    results: List[TicketResult] = []
    try:
        if workers > 1 and len(tickets) > 1:
            with ThreadPoolExecutor(max_workers=min(workers, len(tickets))) as pool:
                futs = [
                    pool.submit(
                        _solve_single_ticket,
                        root, cfg, router, lsp, loop, ui, tp, base_branch,
                        use_worktree=True,
                        create_pr=create_pr,
                        draft_pr=draft_pr,
                        adversarial=adversarial,
                    )
                    for tp in tickets
                ]
                for fut in futs:
                    results.append(fut.result())
        else:
            for ticket_path in tickets:
                try:
                    res = _solve_single_ticket(
                        root, cfg, router, lsp, loop, ui, ticket_path, base_branch,
                        use_worktree=eff_worktree,
                        create_pr=create_pr,
                        draft_pr=draft_pr,
                        adversarial=adversarial,
                    )
                except KeyboardInterrupt:
                    ui.show_warning(f"Обработка {ticket_path.name} прервана (Ctrl+C). Тикет сохранён.")
                    return 130
                results.append(res)
                if not res.ok:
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
