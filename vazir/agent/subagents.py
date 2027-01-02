"""Встроенные роли и запуск изолированных субагентов поверх AgentLoop."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Dict, FrozenSet, List, Optional, Tuple

from vazir.agent.tool_schemas import LSP_READ_TOOLS, PARALLEL_READ_TOOLS
from vazir.core.config import VazirConfig

if TYPE_CHECKING:
    from vazir.agent.loop import AgentLoop, AgentState


@dataclass(frozen=True)
class BuiltinSubagentRole:
    name: str
    description: str
    tier: str
    read_only: bool
    max_steps: int
    allowed_tools: FrozenSet[str]
    system_hint: str


_EXPLORER_TOOLS: FrozenSet[str] = PARALLEL_READ_TOOLS | LSP_READ_TOOLS | frozenset({"load_skill"})
_REVIEWER_TOOLS: FrozenSet[str] = frozenset({
    "read_file", "read_files", "get_skeleton", "grep", "find_files", "get_map",
    "git_status", "git_diff", "git_log", "get_symbols", "find_definition",
    "find_references", "check_file",
})
_TESTER_TOOLS: FrozenSet[str] = _EXPLORER_TOOLS | frozenset({"run_command"})
_ADVERSARY_TOOLS: FrozenSet[str] = frozenset({
    "read_file", "read_files", "get_skeleton", "grep", "find_files",
    "git_diff", "git_log", "write_file", "apply_patch", "run_command",
})
_ADVERSARY_TEST_RUNNERS: Tuple[str, ...] = (
    "pytest", "python -m pytest", "python3 -m pytest",
    "python -m unittest", "python3 -m unittest",
    "npm test", "cargo test", "go test", "flutter test",
    "mvn test", "gradle test",
)

BUILTIN_ROLES: Dict[str, BuiltinSubagentRole] = {
    "explorer": BuiltinSubagentRole(
        name="explorer",
        description="Быстрая read-only разведка репозитория (на fast-модели).",
        tier="fast",
        read_only=True,
        max_steps=8,
        allowed_tools=_EXPLORER_TOOLS,
        system_hint=(
            "You are an isolated explorer subagent. Inspect the codebase thoroughly using read-only tools "
            "and return a concise, factual report with exact file paths, symbol names, and line ranges. Do not propose edits unless asked."
        ),
    ),
    "reviewer": BuiltinSubagentRole(
        name="reviewer",
        description="Независимый код-ревьюер изменений в чистом контексте.",
        tier="primary",
        read_only=True,
        max_steps=8,
        allowed_tools=_REVIEWER_TOOLS,
        system_hint=(
            "You are an independent code reviewer inspecting changes in a fresh context. "
            "Check git_diff and affected files for bugs, edge cases, security/resource issues, and rule compliance. "
            "Report findings grouped by severity (critical/high/medium/low) with exact file:line references."
        ),
    ),
    "tester": BuiltinSubagentRole(
        name="tester",
        description="Диагностика падений тестов и проверочных команд.",
        tier="fast",
        read_only=False,
        max_steps=8,
        allowed_tools=_TESTER_TOOLS,
        system_hint=(
            "You are a test-diagnostics subagent. Reproduce test/lint failures using run_command and read-only tools, "
            "pinpoint the root cause with exact file:line and tracebacks, and report concisely."
        ),
    ),
    "coder": BuiltinSubagentRole(
        name="coder",
        description="Изолированный исполнитель конкретной подзадачи с правом правки файлов.",
        tier="primary",
        read_only=False,
        max_steps=12,
        allowed_tools=frozenset(),  # пусто = стандартный набор без ограничений
        system_hint=(
            "You are a focused implementation subagent. Make minimal, verified edits for the assigned subtask "
            "and report modified files and verification results."
        ),
    ),
    "adversary": BuiltinSubagentRole(
        name="adversary",
        description="Независимый Red Team субагент для поиска уязвимостей и генерации атакующих тестов.",
        tier="primary",
        read_only=False,
        max_steps=8,
        allowed_tools=_ADVERSARY_TOOLS,
        system_hint=(
            "Ты независимый инженер по безопасности и состязательному тестированию (Red Team Adversary). "
            "Твоя цель — найти уязвимости, архитектурные дыры, утечки ресурсов, необработанные исключения "
            "и логические обходы в предложенном коде. Пиши жесткие, минималистичные и детерминированные тесты, "
            "воспроизводящие эксплойт. Не предлагай исправления кода — только тесты, доказывающие наличие проблемы.\n\n"
            "Чеклист векторов атак (Adversary Guidelines):\n"
            "- Границы и типы: пустые структуры, гигантские строки, null/None, NaN, отрицательные числа, Unicode-нормализация, спецсимволы.\n"
            "- Инъекции и парсинг: Path Traversal (../, ..\\), SQL/NoSQL инъекции, Command Injection, ReDoS (катастрофический бэктрекинг регулярок), SSRF.\n"
            "- Состояние и гонки: повторный вызов (replay/idempotency), нарушение порядка вызовов, одновременный доступ к разделяемому ресурсу.\n"
            "- Авторизация и бизнес-логика: подмена ID, обход проверок прав, повышение привилегий, манипуляция суммами/валютами.\n\n"
            "Правила работы:\n"
            "1. Запись и патчи разрешены СТРОГО в файлы внутри tests/adversarial/ (например tests/adversarial/test_redteam_<name>.py).\n"
            "2. Не редактируй production-код.\n"
            "3. После создания тестов обязательно запусти их через run_command (pytest / unittest / npm test / cargo test)."
        ),
    ),
}


_ROLE_ALIASES: Dict[str, str] = {"red_team": "adversary", "red-team": "adversary"}


def resolve_subagent_role(loop: "AgentLoop", role_name: str) -> Tuple[Optional[Dict[str, Any]], str]:
    """Возвращает (спецификация_роли, ошибка) из встроенных ролей или .vazir/.claude/agents/*.md."""
    req = (role_name or "explorer").strip()
    low = _ROLE_ALIASES.get(req.lower(), req.lower())
    if low in BUILTIN_ROLES:
        b = BUILTIN_ROLES[low]
        return {
            "name": b.name,
            "tier": b.tier,
            "model": None,
            "read_only": b.read_only,
            "max_steps": b.max_steps,
            "allowed_tools": set(b.allowed_tools) if b.allowed_tools else None,
            "prompt": b.system_hint,
        }, ""

    prof = loop.extensions.agents.get(req) or next(
        (a for k, a in loop.extensions.agents.items() if k.lower() == low), None
    )
    if prof is not None:
        return {
            "name": prof.name,
            "tier": prof.tier if prof.tier in ("fast", "primary") else "auto",
            "model": prof.model,
            "read_only": prof.read_only,
            "max_steps": prof.max_steps,
            "allowed_tools": set(prof.tools) if prof.tools else None,
            "prompt": prof.prompt,
        }, ""

    avail = sorted({*BUILTIN_ROLES.keys(), *loop.extensions.agents.keys()})
    return None, f"Неизвестная роль субагента '{req}'. Доступны: {', '.join(avail)}"


def is_read_only_subagent_call(loop: "AgentLoop", args: Any) -> bool:
    if not isinstance(args, dict):
        return False
    role = str(args.get("role") or "explorer")
    spec, _ = resolve_subagent_role(loop, role)
    if spec is None:
        return False
    if args.get("read_only") is False:
        return False
    return bool(spec["read_only"])


def run_subagent_task(
    parent_loop: "AgentLoop",
    args: Dict[str, Any],
    parent_state: Optional["AgentState"],
) -> Tuple[bool, str, List[str]]:
    """Запускает дочерний AgentLoop в изолированном AgentState с пробросом бюджета, taint и отмены."""
    from vazir.agent.loop import AgentLoop, AgentState
    from vazir.agent.router import LLMMessage, RouterError, TaskCancelled

    if parent_loop.depth >= 1:
        return False, "Вложенный вызов субагентов запрещён (max_depth=1).", []

    task = str(args.get("task", "") or "").strip()
    if not task:
        return False, "Укажите задачу (task) для субагента.", []

    role_name = str(args.get("role") or "explorer").strip()
    spec, err = resolve_subagent_role(parent_loop, role_name)
    if spec is None:
        return False, err, []

    read_only = bool(spec["read_only"])
    if args.get("read_only") is True:
        read_only = True

    tier_arg = str(args.get("tier") or "").strip().lower()
    tier_override: Optional[str] = (
        tier_arg if tier_arg in ("fast", "primary")
        else (spec["tier"] if spec["tier"] in ("fast", "primary") else None)
    )
    model_override: Optional[str] = spec.get("model")

    try:
        req_steps = int(args.get("max_steps") or spec["max_steps"])
    except (TypeError, ValueError):
        req_steps = int(spec["max_steps"])
    max_steps = max(1, min(15, req_steps))

    label = spec["name"]
    is_adversary = label == "adversary"
    parent_budget = parent_loop.config.budget
    used_cost = parent_state.total_cost_usd if parent_state is not None else 0.0
    remaining_cost = max(0.0, parent_budget.max_cost_usd - used_cost)
    if parent_budget.max_cost_usd > 0 and remaining_cost <= 0.0:
        return False, f"Бюджет задачи исчерпан (${used_cost:.4f} / ${parent_budget.max_cost_usd:.2f}).", []
    share = 0.35 if is_adversary else 0.4
    sub_max_cost = (
        min(remaining_cost, remaining_cost * share)
        if parent_budget.max_cost_usd > 0
        else parent_budget.max_cost_usd
    )

    adv_dir = (parent_loop.config.project.adversarial_test_dir or "tests/adversarial").replace("\\", "/").strip("/")
    safe_cmds = set(parent_loop.config.project.safe_command_prefixes)
    if is_adversary:
        safe_cmds |= set(_ADVERSARY_TEST_RUNNERS)

    sub_cfg = VazirConfig(
        models=parent_loop.config.models,
        selection_mode=parent_loop.config.selection_mode,
        active_model=parent_loop.config.active_model,
        allow_fallback=parent_loop.config.allow_fallback,
        thinking_level=parent_loop.config.thinking_level,
        cooldown_sec=parent_loop.config.cooldown_sec,
        budget=type(parent_budget)(
            max_steps=max_steps,
            max_cost_usd=sub_max_cost,
            budget_warn_ratio=0.0,
            max_context_tokens=parent_budget.max_context_tokens,
            max_tool_output_chars=parent_budget.max_tool_output_chars,
        ),
        project=type(parent_loop.config.project)(
            ignore_dirs=parent_loop.config.project.ignore_dirs,
            ignore_files=parent_loop.config.project.ignore_files,
            safe_command_prefixes=safe_cmds,
            denied_command_patterns=parent_loop.config.project.denied_command_patterns,
            verification_commands=[] if (read_only or is_adversary) else list(parent_loop.config.project.verification_commands),
            access_level="repo" if (read_only or is_adversary) else parent_loop.access_level,
            allow_local_net=parent_loop.config.project.allow_local_net,
            search_provider=parent_loop.config.project.search_provider,
            search_url=parent_loop.config.project.search_url,
            notes_enabled=parent_loop.config.project.notes_enabled,
            auto_lsp_check=False if is_adversary else parent_loop.config.project.auto_lsp_check,
            auto_context_map=False,
            confirm_edits=False if (read_only or is_adversary) else parent_loop.confirm_edits,
            max_checkpoints=parent_loop.config.project.max_checkpoints,
            command_timeout=parent_loop.config.project.command_timeout,
            adversarial_mode=parent_loop.config.project.adversarial_mode,
            adversarial_test_dir=adv_dir,
            adversarial_max_rounds=parent_loop.config.project.adversarial_max_rounds,
        ),
        ui=parent_loop.config.ui,
        prompts=parent_loop.config.prompts,
        mcp_servers=parent_loop.config.mcp_servers,
        hooks=parent_loop.config.hooks,
    )

    def _sub_event(kind: str, msg: str) -> None:
        if kind in ("tool_call", "tool_result", "limit", "budget"):
            parent_loop._emit("subagent", f"[{label}] {msg}")

    sub_loop = AgentLoop(
        parent_loop.root,
        sub_cfg,
        router=parent_loop.router,
        lsp=parent_loop.lsp,
        mcp=parent_loop.mcp,
        extensions=parent_loop.extensions,
        trust_project_extensions=parent_loop.trust_project_extensions,
        on_event=_sub_event,
        confirm_fn=parent_loop.confirm_fn,
        edit_confirm_fn=parent_loop.edit_confirm_fn,
        ask_fn=None,
        auto_confirm=parent_loop.auto_confirm and not (parent_state is not None and parent_state.untrusted_external),
        confirm_edits=False if (read_only or is_adversary) else parent_loop.confirm_edits,
        plan_mode=read_only,
        access_level="repo" if (read_only or is_adversary) else parent_loop.access_level,
        close_lsp_on_finish=False,
        close_mcp_on_finish=False,
        depth=parent_loop.depth + 1,
        tier_override=tier_override,
        model_override=model_override,
        allowed_tools=spec["allowed_tools"],
        agent_label=label,
        custom_system_prompt=spec["prompt"],
        write_scope_prefixes=(adv_dir,) if is_adversary else None,
        command_prefixes_override=_ADVERSARY_TEST_RUNNERS if is_adversary else None,
    )

    sub_state = AgentState(
        messages=[LLMMessage(role="system", content=sub_loop._build_system_prompt())],
        plan_mode=read_only,
    )
    parent_loop._emit("subagent", f"[{label}] старт: {task[:80]}")
    try:
        answer, sub_state = sub_loop.run(
            task,
            state=sub_state,
            cancel_event=parent_loop._active_cancel_event,
        )
        ok = True
    except TaskCancelled:
        raise
    except RouterError as exc:
        answer = f"Ошибка модели субагента [{label}]: {exc}"
        ok = False
    finally:
        if parent_state is not None:
            with parent_loop._state_lock:
                parent_state.total_cost_usd += sub_state.total_cost_usd
                parent_state.total_input_tokens += sub_state.total_input_tokens
                parent_state.total_output_tokens += sub_state.total_output_tokens
                parent_state.total_cached_tokens += sub_state.total_cached_tokens
                parent_state.total_thinking_tokens += sub_state.total_thinking_tokens
                for mk, mv in sub_state.cost_by_model.items():
                    parent_state.cost_by_model[mk] = parent_state.cost_by_model.get(mk, 0.0) + mv
                if sub_state.untrusted_external:
                    parent_state.untrusted_external = True
                for mod_p in sub_state.modified_files:
                    parent_loop._invalidate_file_cache(parent_state, mod_p)
                    if mod_p not in parent_state.modified_files:
                        parent_state.modified_files.append(mod_p)
            if sub_state.untrusted_external:
                parent_loop._emit("taint", "1")

    parent_loop._emit(
        "subagent",
        f"[{label}] завершён (шагов={sub_state.last_steps}, ${sub_state.total_cost_usd:.4f})",
    )
    header = (
        f"[SUBAGENT {label} | steps={sub_state.last_steps} | "
        f"tokens=↑{sub_state.total_input_tokens}/↓{sub_state.total_output_tokens} | "
        f"cost=${sub_state.total_cost_usd:.4f}]"
    )
    if sub_state.modified_files:
        header += f"\nModified files: {', '.join(sub_state.modified_files)}"
    return ok, f"{header}\n{answer}", list(sub_state.modified_files)
