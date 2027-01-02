"""Обработчики настроек, моделей, заметок, MCP, расширений и Doctor."""

from __future__ import annotations

from http import HTTPStatus
from typing import TYPE_CHECKING, Any, Dict, List, Tuple

from vazir.context.extensions import install_extension, remove_extension
from vazir.context.notes import add_note, load_notes, notes_path
from vazir.core.config import (
    ACCESS_LEVELS,
    ATTRIBUTION_MODES,
    MAX_NOTES_BYTES,
    MODEL_SELECTION_MODES,
    PROMPT_MODES,
    THINKING_LEVELS,
    access_level_label,
    discover_ollama_models,
    load_config,
    merge_ollama_models,
    normalize_access_level,
    save_cli_config,
    save_models_config,
    save_prompts_config,
)
from vazir.core.doctor import run_doctor
from vazir.core.settings_service import apply_setting
from vazir.core.setup_wizard import (
    clear_all_credentials,
    is_first_run,
    mark_setup_done,
    provider_key_status,
    refresh_provider_models,
    save_user_credentials,
    poll_github_device_token,
request_github_device_code,
test_provider_key,
)
from vazir.tools.fs import write_text
from vazir.tools.mcp import import_external_mcp_configs

if TYPE_CHECKING:
    from vazir.web import WebAppState


def get_settings_short(app: "WebAppState") -> Dict[str, Any]:
    return {
        "ok": True,
        "settings": {
            "access_level": app.loop.access_level,
            "access_levels": list(ACCESS_LEVELS),
            "plan_mode": bool(app.loop.plan_mode or app.state.plan_mode),
            "confirm_edits": bool(app.loop.confirm_edits),
            "adversarial_mode": bool(
                app.state.adversarial_mode
                if app.state.adversarial_mode is not None
                else app.cfg.project.adversarial_mode
            ),
            "thinking_level": app.router.thinking_level,
            "thinking_levels": list(THINKING_LEVELS),
            "selection_mode": app.router.selection_mode,
            "selection_modes": list(MODEL_SELECTION_MODES),
            "allow_fallback": bool(app.router.allow_fallback),
            "active_prompt": app.cfg.prompts.active_prompt,
            "prompt_modes": list(PROMPT_MODES),
            "max_steps": app.cfg.budget.max_steps,
            "max_cost_usd": app.cfg.budget.max_cost_usd,
            "untrusted_external": bool(app.state.untrusted_external),
        },
    }


def post_settings_short(app: "WebAppState", data: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
    applied: List[str] = []
    errors: List[str] = []
    with app._run_lock:
        any_running = bool(app._active_runs)
    if "access_level" in data:
        raw_lvl = str(data["access_level"]).strip().lower()
        lvl = normalize_access_level(raw_lvl)
        if lvl in ACCESS_LEVELS:
            app.loop.access_level = lvl
            app.cfg.project.access_level = lvl
            app.loop.refresh_system_prompt(app.state)
            applied.append(f"access_level={access_level_label(lvl)}")
        else:
            errors.append(f"Invalid access_level: {raw_lvl}")
    if "plan_mode" in data:
        pm = bool(data["plan_mode"])
        app.state.plan_mode = pm
        if not any_running:
            app.loop.plan_mode = pm
        app.loop.refresh_system_prompt(app.state)
        applied.append(f"plan_mode={pm}")
    if "confirm_edits" in data:
        ce = bool(data["confirm_edits"])
        app.state.confirm_edits = ce
        if not any_running:
            app.loop.confirm_edits = ce
        applied.append(f"confirm_edits={ce}")
    if "adversarial_mode" in data:
        am = bool(data["adversarial_mode"])
        app.state.adversarial_mode = am
        if not any_running:
            app.cfg.project.adversarial_mode = am
        applied.append(f"adversarial_mode={am}")
    if data.get("untaint"):
        app.state.untrusted_external = False
        applied.append("untaint=true")

    for k, v in data.items():
        if k in ("access_level", "plan_mode", "confirm_edits", "adversarial_mode", "untaint", "persist"):
            continue
        if any_running and k in ("selection_mode", "thinking_level"):
            if k == "selection_mode" and str(v).strip().lower() in MODEL_SELECTION_MODES:
                mode_v = str(v).strip().lower()
                app.state.selection_mode = mode_v
                if mode_v != "manual":
                    app.state.active_model = None
                applied.append(f"selection_mode={mode_v}")
                continue
            if k == "thinking_level" and str(v).strip().lower() in THINKING_LEVELS:
                app.state.thinking_level = str(v).strip().lower()
                applied.append(f"thinking_level={app.state.thinking_level}")
                continue
        val_str = ("on" if v else "off") if isinstance(v, bool) else str(v)
        ok_s, msg_s = apply_setting(
            k, val_str, app.cfg, app.router, app.loop, app.state, persist=bool(data.get("persist", False))
        )
        if ok_s:
            if k == "selection_mode":
                app.state.selection_mode = app.router.selection_mode
                if app.router.selection_mode != "manual":
                    app.state.active_model = None
            applied.append(msg_s)
        else:
            errors.append(msg_s)
    app.broadcast("state", app.snapshot_status())
    return (
        HTTPStatus.OK if not errors else HTTPStatus.BAD_REQUEST,
        {"ok": not errors, "applied": applied, "errors": errors, "status": app.snapshot_status()},
    )


def get_settings_full(app: "WebAppState") -> Dict[str, Any]:
    rows, missing = app.router.model_table_data()
    model_details = [
        {
            "name": m.name,
            "provider": m.provider,
            "model": m.model,
            "tier": m.tier,
            "enabled": m.enabled,
            "context_window": m.context_window,
            "cost_per_1k_input": m.cost_per_1k_input,
            "cost_per_1k_output": m.cost_per_1k_output,
            "has_key": bool(m.resolve_api_key()) if m.provider != "ollama" else True,
            "cooldown_remaining": app.router.cooldown_remaining(m.name),
        }
        for m in app.cfg.models
    ]
    return {
        "ok": True,
        "providers": provider_key_status(app.cfg),
        "routing": {
            "selection_mode": app.router.selection_mode,
            "selection_modes": list(MODEL_SELECTION_MODES),
            "active_model": app.router.active_model or "",
            "allow_fallback": bool(app.router.allow_fallback),
            "thinking_level": app.router.thinking_level,
            "thinking_levels": list(THINKING_LEVELS),
            "cooldown_sec": app.cfg.cooldown_sec,
        },
        "budget": {
            "max_steps": app.cfg.budget.max_steps,
            "max_cost_usd": app.cfg.budget.max_cost_usd,
            "budget_warn_ratio": app.cfg.budget.budget_warn_ratio,
            "max_context_tokens": app.cfg.budget.max_context_tokens,
            "max_tool_output_chars": app.cfg.budget.max_tool_output_chars,
        },
        "project": {
            "access_level": app.loop.access_level,
            "access_levels": list(ACCESS_LEVELS),
            "plan_mode": bool(app.loop.plan_mode or app.state.plan_mode),
            "confirm_edits": bool(app.loop.confirm_edits),
            "auto_lsp_check": bool(app.cfg.project.auto_lsp_check),
            "auto_context_map": bool(app.cfg.project.auto_context_map),
            "notes_enabled": bool(app.cfg.project.notes_enabled),
            "allow_local_net": bool(app.cfg.project.allow_local_net),
            "command_timeout": app.cfg.project.command_timeout,
            "verification_commands": list(app.cfg.project.verification_commands),
            "safe_command_prefixes": sorted(app.cfg.project.safe_command_prefixes),
            "denied_command_patterns": sorted(app.cfg.project.denied_command_patterns),
        },
        "attribution": {
            "mode": app.cfg.attribution.mode,
            "modes": list(ATTRIBUTION_MODES),
            "co_author_name": app.cfg.attribution.co_author_name,
            "co_author_email": app.cfg.attribution.co_author_email,
            "pr_badge": bool(app.cfg.attribution.pr_badge),
            "dco_signoff": bool(app.cfg.attribution.dco_signoff),
        },
        "prompts": {
            "active_prompt": app.cfg.prompts.active_prompt,
            "prompt_modes": list(PROMPT_MODES),
            "custom_prompt": app.cfg.prompts.custom_prompt,
            "effective_prompt": app.loop._build_system_prompt(app.state),
        },
        "ui": {
            "submit_key": app.cfg.ui.submit_key,
            "auto_save_model": bool(app.cfg.ui.auto_save_model),
            "terminal_title": bool(app.cfg.ui.terminal_title),
            "notify_on_complete": bool(app.cfg.ui.notify_on_complete),
            "notify_threshold_sec": app.cfg.ui.notify_threshold_sec,
            "show_logo": bool(app.cfg.ui.show_logo),
        },
        "models": rows,
        "model_details": model_details,
        "missing": missing,
        "tools": {
            "mcp": app.loop.mcp.status_rows(),
            "lsp": [
                {"lang": lang, "cmd": " ".join(cmd)}
                for lang, cmd in sorted(app.cached_lsp_servers().items())
            ],
            "skills": [
                {"name": s.name, "source": s.source, "description": s.description}
                for _, s in sorted(app.loop.extensions.skills.items())
            ],
            "commands": [
                {"name": f"/{n}", "source": c.source, "description": c.description}
                for n, c in sorted(app.loop.extensions.commands.items())
            ],
            "extensions": [
                {
                    "name": e.name,
                    "version": e.version,
                    "source": e.source,
                    "enabled": e.enabled,
                    "description": e.description,
                }
                for e in app.loop.extensions.extensions
            ],
            "hooks": [
                {
                    "event": h.event,
                    "matcher": h.matcher,
                    "command": h.command,
                    "source": h.source,
                    "trusted": bool(h.trusted),
                }
                for h in app.loop._all_hooks()
            ],
        },
    }


def post_settings_full(app: "WebAppState", data: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
    persist = bool(data.get("persist", False))
    applied: List[str] = []
    errors: List[str] = []

    if "access_level" in data:
        lvl = str(data["access_level"]).strip().lower()
        if lvl in ACCESS_LEVELS:
            app.loop.access_level = lvl
            app.cfg.project.access_level = lvl
            applied.append(f"access_level={lvl}")
        else:
            errors.append(f"Invalid access_level: {lvl}")
    if "plan_mode" in data:
        pm = bool(data["plan_mode"])
        app.loop.plan_mode = pm
        app.state.plan_mode = pm
        applied.append(f"plan_mode={pm}")
    if "allow_local_net" in data:
        app.cfg.project.allow_local_net = bool(data["allow_local_net"])
        applied.append("allow_local_net")
    if "command_timeout" in data:
        try:
            app.cfg.project.command_timeout = max(5, int(data["command_timeout"]))
            applied.append("command_timeout")
        except (TypeError, ValueError):
            errors.append("Invalid command_timeout")
    if "max_context_tokens" in data:
        try:
            app.cfg.budget.max_context_tokens = max(4000, int(data["max_context_tokens"]))
            applied.append("max_context_tokens")
        except (TypeError, ValueError):
            errors.append("Invalid max_context_tokens")
    if "max_tool_output_chars" in data:
        try:
            app.cfg.budget.max_tool_output_chars = max(500, int(data["max_tool_output_chars"]))
            applied.append("max_tool_output_chars")
        except (TypeError, ValueError):
            errors.append("Invalid max_tool_output_chars")
    if "verification_commands" in data and isinstance(data["verification_commands"], list):
        app.cfg.project.verification_commands = [
            str(x).strip() for x in data["verification_commands"] if str(x).strip()
        ]
        applied.append("verification_commands")
    if "custom_prompt" in data:
        app.cfg.prompts.custom_prompt = str(data["custom_prompt"] or "")
        applied.append("custom_prompt")
    if isinstance(data.get("attribution"), dict):
        _apply_attribution_payload(app, data["attribution"])
        applied.append("attribution")

    handled = {
        "persist",
        "access_level",
        "plan_mode",
        "allow_local_net",
        "command_timeout",
        "max_context_tokens",
        "max_tool_output_chars",
        "verification_commands",
        "custom_prompt",
        "attribution",
    }
    for k, v in data.items():
        if k in handled:
            continue
        val_str = ("on" if v else "off") if isinstance(v, bool) else str(v)
        ok_s, msg_s = apply_setting(
            k, val_str, app.cfg, app.router, app.loop, app.state, persist=False
        )
        if ok_s:
            applied.append(msg_s)
        else:
            errors.append(msg_s)
    app.loop.refresh_system_prompt(app.state)
    if persist and not errors:
        save_models_config(app.cfg)
        save_cli_config(app.cfg)
        save_prompts_config(app.cfg)
    app.broadcast("state", app.snapshot_status())
    return (
        HTTPStatus.OK if not errors else HTTPStatus.BAD_REQUEST,
        {"ok": not errors, "applied": applied, "errors": errors, "status": app.snapshot_status()},
    )


def list_models(app: "WebAppState") -> Dict[str, Any]:
    rows, missing = app.router.model_table_data()
    return {
        "ok": True,
        "models": rows,
        "missing": missing,
        "active_model": app.router.active_model or "",
        "selection_mode": app.router.selection_mode,
        "allow_fallback": app.router.allow_fallback,
        "thinking_level": app.router.thinking_level,
    }


def select_model(app: "WebAppState", data: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
    target = str(data.get("model", "") or "").strip()
    if not target:
        return HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Missing model"}
    with app._run_lock:
        any_running = bool(app._active_runs)
    if any_running:
        if target.lower() in ("auto", "cascade"):
            app.state.active_model = None
            app.state.selection_mode = "auto"
            msg = "Включён каскадный режим выбора модели для текущей сессии (auto)."
            ok = True
        else:
            found = app.router._find_model(target)
            if found is None:
                return HTTPStatus.BAD_REQUEST, {"ok": False, "error": f"Модель '{target}' не найдена.", "status": app.snapshot_status()}
            app.state.active_model = found.name
            app.state.selection_mode = "manual"
            msg = f"Модель текущей сессии: {found.model} ({found.provider})"
            ok = True
        app.broadcast("state", app.snapshot_status())
        return HTTPStatus.OK, {"ok": ok, "message": msg, "status": app.snapshot_status()}
    ok, msg = app.router.select_model(target)
    if ok:
        app.state.active_model = app.router.active_model
        app.state.selection_mode = app.router.selection_mode
        app.cfg.selection_mode = app.router.selection_mode
        app.cfg.active_model = app.router.active_model
        if app.cfg.ui.auto_save_model:
            save_models_config(app.cfg)
        app.broadcast("state", app.snapshot_status())
    return HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST, {"ok": ok, "message": msg, "status": app.snapshot_status()}


def discover_ollama(app: "WebAppState", data: Dict[str, Any]) -> Dict[str, Any]:
    ollama_cfg = next((m for m in app.cfg.models if m.provider == "ollama"), None)
    base_url = ollama_cfg.base_url if ollama_cfg else None
    tags = discover_ollama_models(base_url, timeout=1.5)
    added = merge_ollama_models(app.cfg, tags, base_url=base_url) if tags else 0
    if added:
        app.router.models = list(app.cfg.models)
        if data.get("persist"):
            save_models_config(app.cfg, include_discovered=True)
    rows, _ = app.router.model_table_data()
    return {"ok": True, "discovered": tags, "added": added, "models": rows}


def refresh_models(app: "WebAppState", data: Dict[str, Any]) -> Dict[str, Any]:
    raw_provs = data.get("providers")
    provs = [str(p).strip().lower() for p in raw_provs if str(p).strip()] if isinstance(raw_provs, list) else None
    persist = bool(data.get("persist", True))
    ref = refresh_provider_models(app.cfg, providers=provs, persist=persist, timeout=3.5)
    app.router.models = list(app.cfg.models)
    app.broadcast("state", app.snapshot_status())
    rows, missing = app.router.model_table_data()
    full = get_settings_full(app)
    return {
        "ok": True,
        **ref,
        "models": rows,
        "missing": missing,
        "model_details": full["model_details"],
        "providers": full["providers"],
        "status": app.snapshot_status(),
    }


def get_setup_status(app: "WebAppState") -> Dict[str, Any]:
    return {
        "ok": True,
        "setup_needed": is_first_run(app.cfg),
        "providers": provider_key_status(app.cfg),
        "routing": {
            "selection_mode": app.router.selection_mode,
            "thinking_level": app.router.thinking_level,
            "active_model": app.router.active_model or "",
            "selection_modes": list(MODEL_SELECTION_MODES),
            "thinking_levels": list(THINKING_LEVELS),
        },
        "defaults": {
            "access_level": app.loop.access_level,
            "confirm_edits": bool(app.loop.confirm_edits),
            "max_cost_usd": app.cfg.budget.max_cost_usd,
        },
    }


def post_setup_save(app: "WebAppState", data: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
    if data.get("skip"):
        mark_setup_done(True)
        return HTTPStatus.OK, {"ok": True, "setup_needed": False, "status": app.snapshot_status()}

    cred_updates: Dict[str, str | None] = {}
    raw_keys = data.get("keys")
    if isinstance(raw_keys, dict):
        for env_k, raw_v in raw_keys.items():
            sk = str(env_k).strip()
            if not sk:
                continue
            if raw_v is None:
                cred_updates[sk] = None
            else:
                sv = str(raw_v).strip()
                if sv and "..." not in sv:
                    cred_updates[sk] = sv
    raw_clear = data.get("clear_keys")
    if isinstance(raw_clear, list):
        for env_k in raw_clear:
            sk = str(env_k).strip()
            if sk:
                cred_updates[sk] = None
    raw_urls = data.get("base_urls")
    if isinstance(raw_urls, dict):
        url_to_prov = {
            "OPENAI_BASE_URL": "openai",
            "ANTHROPIC_BASE_URL": "anthropic",
            "GEMINI_BASE_URL": "gemini",
            "OLLAMA_HOST": "ollama",
        }
        for env_u, raw_u in raw_urls.items():
            su = str(env_u).strip()
            if su not in url_to_prov:
                continue
            val_u = str(raw_u or "").strip()
            cred_updates[su] = val_u or None
            if val_u:
                prov_u = url_to_prov[su]
                for m in app.cfg.models:
                    if m.provider == prov_u:
                        m.base_url = val_u
    if "ollama_url" in data:
        o_url = str(data.get("ollama_url") or "").strip()
        cred_updates["OLLAMA_HOST"] = o_url or None
        if o_url:
            for m in app.cfg.models:
                if m.provider == "ollama":
                    m.base_url = o_url
    if cred_updates:
        save_user_credentials(cred_updates, apply_env=True)

    if data.get("selection_mode") in MODEL_SELECTION_MODES:
        app.router.set_selection_mode(str(data["selection_mode"]))
        app.cfg.selection_mode = app.router.selection_mode
        app.state.selection_mode = app.router.selection_mode
    if data.get("thinking_level") in THINKING_LEVELS:
        app.router.set_thinking_level(str(data["thinking_level"]))
        app.cfg.thinking_level = app.router.thinking_level
        app.state.thinking_level = app.router.thinking_level
    if "access_level" in data:
        norm_acc = normalize_access_level(str(data["access_level"]))
        if norm_acc in ACCESS_LEVELS:
            app.loop.access_level = norm_acc
            app.cfg.project.access_level = norm_acc
    if "confirm_edits" in data:
        ce = bool(data["confirm_edits"])
        app.loop.confirm_edits = ce
        app.cfg.project.confirm_edits = ce
        app.state.confirm_edits = ce
    if "max_cost_usd" in data:
        try:
            app.cfg.budget.max_cost_usd = max(0.0, float(data["max_cost_usd"]))
        except (TypeError, ValueError):
            pass

    ref_res: Dict[str, Any] = {}
    if data.get("refresh_models", True):
        ref_res = refresh_provider_models(app.cfg, persist=True, timeout=3.5)
        app.router.models = list(app.cfg.models)

    save_models_config(app.cfg, include_discovered=True)
    save_cli_config(app.cfg)
    mark_setup_done(True)
    app.loop.refresh_system_prompt(app.state)
    app.broadcast("state", app.snapshot_status())
    return HTTPStatus.OK, {
        "ok": True,
        "setup_needed": False,
        "providers": provider_key_status(app.cfg),
        "refresh": ref_res,
        "status": app.snapshot_status(),
        "models": app.router.model_table_data()[0],
    }


def _apply_attribution_payload(app: "WebAppState", data: Dict[str, Any]) -> Dict[str, Any]:
    attr = app.cfg.attribution
    if data.get("mode") is not None:
        m = str(data["mode"]).strip().lower()
        if m in ATTRIBUTION_MODES:
            attr.mode = m
    if data.get("co_author_name") is not None:
        name = str(data["co_author_name"]).strip()
        if name:
            attr.co_author_name = name[:120]
    if data.get("co_author_email") is not None:
        email = str(data["co_author_email"]).strip()
        if email:
            attr.co_author_email = email[:160]
    if "pr_badge" in data and data["pr_badge"] is not None:
        attr.pr_badge = bool(data["pr_badge"])
    if "dco_signoff" in data and data["dco_signoff"] is not None:
        attr.dco_signoff = bool(data["dco_signoff"])
    app.cfg.project.attribution = attr
    return {
        "mode": attr.mode,
        "co_author_name": attr.co_author_name,
        "co_author_email": attr.co_author_email,
        "pr_badge": bool(attr.pr_badge),
        "dco_signoff": bool(attr.dco_signoff),
    }


def post_attribution_settings(app: "WebAppState", data: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
    if data.get("mode") is not None and str(data["mode"]).strip().lower() not in ATTRIBUTION_MODES:
        return HTTPStatus.BAD_REQUEST, {"ok": False, "error": f"Неизвестный режим: {data['mode']}"}
    updated = _apply_attribution_payload(app, data)
    if data.get("persist", True):
        save_cli_config(app.cfg)
    return HTTPStatus.OK, {"ok": True, "attribution": updated, "status": app.snapshot_status()}


def start_github_device_flow_api(app: "WebAppState", data: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
    client_id = str(data.get("client_id", "") or "").strip() or None
    res = request_github_device_code(client_id=client_id)
    return (HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_REQUEST), res


def poll_github_device_flow_api(app: "WebAppState", data: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
    device_code = str(data.get("device_code", "") or "").strip()
    client_id = str(data.get("client_id", "") or "").strip() or None
    if not device_code:
        return HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Укажите device_code"}
    res = poll_github_device_token(device_code, client_id=client_id)
    if res.get("status") == "approved":
        app.broadcast("state", app.snapshot_status())
    return (HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_REQUEST), res


def test_provider_key_api(app: "WebAppState", data: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
    prov = str(data.get("provider", "") or "").strip().lower()
    if not prov:
        return HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Укажите provider"}
    api_key = str(data.get("api_key", "") or "").strip()
    base_url = str(data.get("base_url", "") or "").strip()
    if not base_url:
        m_match = next((m for m in app.cfg.models if m.provider == prov and m.base_url), None)
        if m_match and m_match.base_url:
            base_url = m_match.base_url
    res = test_provider_key(prov, api_key=api_key, base_url=base_url, timeout=2.5)
    return HTTPStatus.OK, res


def clear_all_keys_api(app: "WebAppState") -> Tuple[int, Dict[str, Any]]:
    clear_all_credentials(apply_env=True)
    app.broadcast("state", app.snapshot_status())
    return HTTPStatus.OK, {
        "ok": True,
        "providers": provider_key_status(app.cfg),
        "models": app.router.model_table_data()[0],
        "status": app.snapshot_status(),
    }


def run_doctor_ping(app: "WebAppState") -> Dict[str, Any]:
    checks = run_doctor(app.root, app.cfg, app.router, app.lsp, ping=True)
    return {
        "ok": not any(c.status == "ERR" for c in checks),
        "checks": [{"status": c.status, "category": c.category, "message": c.message} for c in checks],
    }


def get_notes(app: "WebAppState") -> Dict[str, Any]:
    return {"ok": True, "content": load_notes(app.root)}


def post_notes(app: "WebAppState", data: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
    if "note" in data:
        ok_n, msg_n = add_note(app.root, str(data.get("note", "")))
        if ok_n:
            app.loop.refresh_system_prompt(app.state)
        return HTTPStatus.OK if ok_n else HTTPStatus.BAD_REQUEST, {
            "ok": ok_n, "message": msg_n, "content": load_notes(app.root)
        }
    if "content" in data:
        raw_txt = str(data.get("content", "") or "")
        if len(raw_txt.encode("utf-8")) > MAX_NOTES_BYTES * 2:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Заметки слишком большие"}
        write_text(notes_path(app.root), raw_txt, "\n")
        app.loop.refresh_system_prompt(app.state)
        return HTTPStatus.OK, {"ok": True, "message": "Заметки сохранены", "content": load_notes(app.root)}
    return HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Ожидается note или content"}


def mcp_reload(app: "WebAppState") -> Dict[str, Any]:
    app.loop.reload_extensions()
    app.loop.mcp.discover_tools(force=True, auto_confirm=True)
    app.loop.refresh_system_prompt(app.state)
    return {
        "ok": True,
        "mcp": app.loop.mcp.status_rows(),
        "skills_count": len(app.loop.extensions.skills),
        "commands_count": len(app.loop.extensions.commands),
        "extensions_count": len(app.loop.extensions.extensions),
    }


def mcp_import(app: "WebAppState") -> Dict[str, Any]:
    count, imported, saved = import_external_mcp_configs(app.root, existing=app.cfg.mcp_servers)
    if count:
        reloaded = load_config(app.root)
        app.cfg.mcp_servers = reloaded.mcp_servers
        app.loop.config.mcp_servers = reloaded.mcp_servers
        app.loop.reload_extensions()
        app.loop.refresh_system_prompt(app.state)
    return {
        "ok": True,
        "count": count,
        "imported": imported,
        "saved": str(saved) if saved else "",
        "mcp": app.loop.mcp.status_rows(),
    }


def ext_install(app: "WebAppState", data: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
    src = str(data.get("source", "") or "").strip()
    if not src:
        return HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Укажите путь или git URL расширения"}
    ok_e, msg_e = install_extension(src)
    if ok_e:
        app.loop.reload_extensions()
        app.loop.refresh_system_prompt(app.state)
    return HTTPStatus.OK if ok_e else HTTPStatus.BAD_REQUEST, {"ok": ok_e, "message": msg_e}


def ext_remove(app: "WebAppState", data: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
    name = str(data.get("name", "") or "").strip()
    if not name:
        return HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Укажите имя расширения"}
    ok_e, msg_e = remove_extension(name)
    if ok_e:
        app.loop.reload_extensions()
        app.loop.refresh_system_prompt(app.state)
    return HTTPStatus.OK if ok_e else HTTPStatus.BAD_REQUEST, {"ok": ok_e, "message": msg_e}
