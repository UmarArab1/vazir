"""Общий сервис применения и сохранения настроек для CLI и Web UI."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Callable, Optional, Tuple

from vazir.core.config import (
    PROMPT_MODES,
    VazirConfig,
    save_cli_config,
    save_models_config,
    save_prompts_config,
)

if TYPE_CHECKING:
    from vazir.agent.loop import AgentLoop, AgentState
    from vazir.agent.router import ModelRouter


def parse_bool_arg(raw: str) -> Optional[bool]:
    low = raw.strip().lower()
    if low in ("on", "1", "true", "yes", "да"):
        return True
    if low in ("off", "0", "false", "no", "нет"):
        return False
    return None


def apply_setting(
    key: str,
    val: str,
    cfg: VazirConfig,
    router: "ModelRouter",
    loop: "AgentLoop",
    state: Optional["AgentState"],
    *,
    on_ui_change: Optional[Callable[[Any], None]] = None,
    persist: bool = False,
) -> Tuple[bool, str]:
    k = key.strip().lower()
    v = val.strip()
    target_file = "cli"
    if k == "submit_key":
        low = v.lower()
        if low not in ("enter", "ctrl+enter"):
            return False, "Допустимые значения submit_key: enter, ctrl+enter"
        cfg.ui.submit_key = low
        if on_ui_change is not None:
            on_ui_change(cfg.ui)
    elif k in ("auto_save_model", "terminal_title", "notify_on_complete", "show_logo"):
        b = parse_bool_arg(v)
        if b is None:
            return False, f"Ожидается on/off для {k}"
        setattr(cfg.ui, k, b)
        if on_ui_change is not None:
            on_ui_change(cfg.ui)
    elif k in ("notify_threshold_sec", "max_steps", "cooldown_sec"):
        try:
            num = int(v)
        except ValueError:
            return False, f"Ожидается целое число для {k}"
        if k == "notify_threshold_sec":
            cfg.ui.notify_threshold_sec = max(0, num)
            if on_ui_change is not None:
                on_ui_change(cfg.ui)
        elif k == "max_steps":
            cfg.budget.max_steps = max(1, num)
        else:
            cfg.cooldown_sec = max(0, num)
            router.cooldown_sec = cfg.cooldown_sec
            target_file = "models"
    elif k in ("max_cost_usd", "budget_warn_ratio"):
        try:
            fnum = float(v)
        except ValueError:
            return False, f"Ожидается число для {k}"
        if k == "max_cost_usd":
            cfg.budget.max_cost_usd = max(0.0, fnum)
        else:
            cfg.budget.budget_warn_ratio = max(0.0, min(1.0, fnum))
    elif k == "allow_fallback":
        b = parse_bool_arg(v)
        if b is None:
            return False, "Ожидается on/off для allow_fallback"
        router.allow_fallback = b
        cfg.allow_fallback = b
        target_file = "models"
    elif k == "selection_mode":
        ok, msg = router.set_selection_mode(v)
        if not ok:
            return False, msg
        cfg.selection_mode = router.selection_mode
        cfg.active_model = router.active_model
        target_file = "models"
    elif k == "thinking_level":
        ok, msg = router.set_thinking_level(v)
        if not ok:
            return False, msg
        cfg.thinking_level = router.thinking_level
        if state is not None:
            state.thinking_level = router.thinking_level
        target_file = "models"
    elif k in ("auto_context_map", "auto_lsp_check", "notes_enabled", "confirm_edits", "adversarial_mode"):
        b = parse_bool_arg(v)
        if b is None:
            return False, f"Ожидается on/off для {k}"
        setattr(cfg.project, k, b)
        if k == "confirm_edits":
            loop.confirm_edits = b
        if k == "adversarial_mode" and state is not None:
            state.adversarial_mode = b
        if k == "notes_enabled" and state is not None:
            loop.refresh_system_prompt(state)
    elif k == "active_prompt":
        low = v.lower()
        if low not in PROMPT_MODES:
            return False, f"Допустимые значения active_prompt: {', '.join(PROMPT_MODES)}"
        cfg.prompts.active_prompt = low
        if state is not None:
            state.prompt_mode = low
            loop.refresh_system_prompt(state)
        target_file = "prompts"
    else:
        return False, f"Неизвестный параметр настройки: '{key}'"

    if persist:
        if target_file == "models":
            save_models_config(cfg)
        elif target_file == "prompts":
            save_prompts_config(cfg)
        else:
            save_cli_config(cfg)
    return True, f"Настройка {k} = {v}" + (" (сохранено)" if persist else "")
