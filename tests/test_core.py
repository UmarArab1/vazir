"""Тесты для vazir.core (security, safety, config)."""

import json
from pathlib import Path

from vazir.core.config import (
    VazirConfig,
    default_models,
    discover_ollama_models,
    ensure_user_configs,
    load_config,
    merge_ollama_models,
    save_models_config,
    save_prompts_config,
)
from vazir.core.doctor import format_doctor_report, run_doctor
from vazir.core.safety import SafetyManager
from vazir.core.security import is_allowed, is_secret, resolve_inside
from vazir.core.sessions import SessionManager


def test_is_secret_and_templates():
    assert is_secret(Path(".env"))
    assert is_secret(Path(".env.production"))
    assert is_secret(Path("id_rsa"))
    assert is_secret(Path(".npmrc"))
    assert is_secret(Path(".ssh/config"))
    assert is_secret(Path("cert.pem"))
    assert is_secret(Path("cert.pfx"))
    assert not is_secret(Path(".env.example"))
    assert not is_secret(Path("app.py"))


def test_resolve_inside_blocks_escape_and_backups(tmp_path: Path):
    root = tmp_path / "proj"
    root.mkdir()
    sibling = tmp_path / "proj2"
    sibling.mkdir()
    (sibling / "secret.txt").write_text("x", encoding="utf-8")
    (root / "ok.py").write_text("print(1)", encoding="utf-8")
    (root / ".env").write_text("KEY=1", encoding="utf-8")
    (root / ".ai_backups").mkdir()
    (root / ".ai_backups" / "dump.json").write_text("{}", encoding="utf-8")

    assert resolve_inside(root, "ok.py") == (root / "ok.py").resolve()
    assert resolve_inside(root, "../proj2/secret.txt") is None
    assert resolve_inside(root, ".env") is None
    assert resolve_inside(root, ".ai_backups/dump.json") is None
    assert not is_allowed(root, root)


def test_safety_checkpoint_rollback_and_rewind(tmp_path: Path):
    target = tmp_path / "a.txt"
    created = tmp_path / "b.txt"
    target.write_text("v1", encoding="utf-8")

    cp1 = SafetyManager.create_checkpoint(tmp_path, [target, created], label="step1")
    target.write_text("v2", encoding="utf-8")
    created.write_text("new", encoding="utf-8")

    cp2 = SafetyManager.create_checkpoint(tmp_path, [target], label="step2")
    target.write_text("v3", encoding="utf-8")

    cps = SafetyManager.list_checkpoints(tmp_path)
    assert [c["id"] for c in cps] == [cp1, cp2]
    assert cps[0]["label"] == "step1"

    ok, msg = SafetyManager.rewind_to(tmp_path, cp1)
    assert ok, msg
    assert target.read_text(encoding="utf-8") == "v1"
    assert not created.exists()
    assert SafetyManager.list_checkpoints(tmp_path) == []


def test_load_config_from_json_and_explicit_toml(tmp_path: Path):
    cfg_file = tmp_path / ".vazir.json"
    cfg_file.write_text(json.dumps({
        "budget": {"max_steps": 7, "max_cost_usd": 0.25},
        "project": {
            "verification_commands": ["pytest"],
            "auto_lsp_check": False,
            "ignore_dirs": ["custom_cache"],
        },
        "models": [{"name": "local", "provider": "ollama", "model": "qwen2.5-coder:7b"}],
    }), encoding="utf-8")

    cfg = load_config(tmp_path)
    assert cfg.source_path == cfg_file
    assert cfg.budget.max_steps == 7
    assert cfg.budget.max_cost_usd == 0.25
    assert cfg.project.verification_commands == ["pytest"]
    assert cfg.project.auto_lsp_check is False
    assert "custom_cache" in cfg.project.ignore_dirs
    assert len(cfg.models) == 1
    assert cfg.models[0].provider == "ollama"

    toml_file = tmp_path / "custom.toml"
    toml_file.write_text('[budget]\nmax_steps = 4\n', encoding="utf-8")
    cfg_toml = load_config(tmp_path, explicit_path=toml_file)
    assert cfg_toml.source_path == toml_file
    assert cfg_toml.budget.max_steps == 4


def test_safety_pinned_checkpoint_survives_rotation(tmp_path: Path):
    target = tmp_path / "f.txt"
    target.write_text("v0", encoding="utf-8")
    pinned_cp = SafetyManager.create_checkpoint(tmp_path, [target], label="task_start", max_checkpoints=2, pinned=True)
    for i in range(1, 5):
        target.write_text(f"v{i}", encoding="utf-8")
        SafetyManager.create_checkpoint(tmp_path, [target], label=f"step{i}", max_checkpoints=2)

    ids = [c["id"] for c in SafetyManager.list_checkpoints(tmp_path)]
    assert pinned_cp in ids
    ok, _ = SafetyManager.rewind_to(tmp_path, pinned_cp)
    assert ok
    assert target.read_text(encoding="utf-8") == "v0"


def test_user_config_layering_and_invalid_config_warnings(tmp_path: Path, monkeypatch):
    fake_home = tmp_path / "home"
    proj = tmp_path / "proj"
    (fake_home / ".config" / "vazir").mkdir(parents=True)
    proj.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    (fake_home / ".config" / "vazir" / "config.json").write_text(json.dumps({
        "budget": {"max_steps": 15, "max_cost_usd": 2.5},
        "project": {"auto_lsp_check": False},
    }), encoding="utf-8")
    (proj / ".vazir.json").write_text(json.dumps({
        "budget": {"max_steps": 6},
    }), encoding="utf-8")

    cfg = load_config(proj)
    assert cfg.user_config_path == fake_home / ".config" / "vazir" / "config.json"
    assert cfg.source_path == proj / ".vazir.json"
    assert cfg.budget.max_steps == 6
    assert cfg.budget.max_cost_usd == 2.5
    assert cfg.project.auto_lsp_check is False
    assert cfg.warnings == []

    (proj / ".vazir.json").write_text("{broken json", encoding="utf-8")
    bad_cfg = load_config(proj)
    assert bad_cfg.warnings


def test_split_configs_auto_creation_and_session_manager(tmp_path: Path, monkeypatch):
    fake_home = tmp_path / "home"
    proj = tmp_path / "proj"
    fake_home.mkdir()
    proj.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.delenv("VAZIR_CONFIG_DIR", raising=False)

    paths = ensure_user_configs()
    assert paths["models"].is_file()
    assert paths["cli"].is_file()
    assert paths["prompts"].is_file()

    cfg = load_config(proj)
    cfg.selection_mode = "fast"
    cfg.prompts.active_prompt = "custom"
    cfg.prompts.custom_prompt = "Be ultra concise."
    save_models_config(cfg)
    save_prompts_config(cfg)

    reloaded = load_config(proj)
    assert reloaded.selection_mode == "fast"
    assert reloaded.prompts.active_prompt == "custom"
    assert reloaded.prompts.custom_prompt == "Be ultra concise."
    assert set(reloaded.config_files.keys()) >= {"models", "cli", "prompts"}

    mgr = SessionManager(proj)
    rec = mgr.create_session("Тест сессия", selection_mode="fast", prompt_mode="custom")
    rec.messages.append({"role": "user", "content": "hello"})
    mgr.save(rec)
    loaded = mgr.load(rec.id)
    assert loaded is not None and loaded.title == "Тест сессия"
    assert len(mgr.list_sessions()) == 1
    assert mgr.delete(rec.id)
    assert mgr.list_sessions() == []


def test_multi_provider_models_ollama_discovery_and_doctor(tmp_path: Path, monkeypatch):
    import io
    import urllib.request
    from vazir.agent.router import ModelRouter
    from vazir.tools.lsp import LSPManager

    defaults = default_models()
    assert sum(1 for m in defaults if m.provider == "gemini") >= 3
    assert sum(1 for m in defaults if m.provider == "openai") >= 2
    assert sum(1 for m in defaults if m.provider == "anthropic") >= 2

    class _Resp(io.BytesIO):
        def __enter__(self):
            return self
        def __exit__(self, *a):
            self.close()
            return False

    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda req, timeout=1.0: _Resp(b'{"models":[{"name":"codellama:7b"},{"name":"deepseek-coder:33b"}]}'),
    )
    tags = discover_ollama_models("http://localhost:11434")
    assert tags == ["codellama:7b", "deepseek-coder:33b"]

    cfg = VazirConfig()
    added = merge_ollama_models(cfg, tags)
    assert added == 2
    added_map = {m.model: m for m in cfg.models}
    assert added_map["codellama:7b"].tier == "fast"
    assert added_map["deepseek-coder:33b"].tier == "primary"

    checks = run_doctor(tmp_path, cfg, ModelRouter(cfg.models), LSPManager(tmp_path))
    report = format_doctor_report(checks)
    assert "Диагностика vazir (doctor):" in report
    assert "codellama:7b" in report


def test_core_lazy_doctor_export_budget_bounds_and_discovered_models(tmp_path: Path):
    from vazir import core
    from vazir.core.config import ModelConfig

    assert hasattr(core, "DoctorCheck")
    assert hasattr(core, "run_doctor")
    assert hasattr(core, "format_doctor_report")

    bad_cfg_file = tmp_path / ".vazir.json"
    bad_cfg_file.write_text(json.dumps({
        "budget": {
            "max_steps": 0,
            "max_cost_usd": -5.0,
            "max_context_tokens": 0,
            "max_tool_output_chars": -10,
        }
    }), encoding="utf-8")
    cfg = load_config(tmp_path, include_user_config=False)
    assert cfg.budget.max_steps == 1
    assert cfg.budget.max_cost_usd == 0.0
    assert cfg.budget.max_context_tokens == 1
    assert cfg.budget.max_tool_output_chars == 1

    cfg_models = VazirConfig(models=[ModelConfig(name="main", provider="openai", model="gpt-4.1")])
    merge_ollama_models(cfg_models, ["qwen2.5-coder:7b", "deepseek-r1:32b"])
    cfg_models.active_model = "ollama-qwen2.5-coder:7b"
    saved_path = save_models_config(cfg_models, target_dir=tmp_path)
    saved = json.loads(saved_path.read_text(encoding="utf-8"))
    saved_names = [m["name"] for m in saved["models"]]
    assert "main" in saved_names
    assert "ollama-qwen2.5-coder:7b" in saved_names
    assert "ollama-deepseek-r1:32b" not in saved_names


def test_model_context_window_thinking_level_and_session_fields(tmp_path: Path):
    from vazir.core.config import ModelConfig, default_models

    defaults = {m.name: m for m in default_models()}
    assert defaults["ollama-local"].context_window == 32_000

    cfg = VazirConfig(
        models=[ModelConfig(
            name="custom-m",
            provider="openai",
            model="o3-mini",
            context_window=64_000,
            thinking_level="medium",
        )],
        thinking_level="high",
    )
    saved_path = save_models_config(cfg, target_dir=tmp_path)
    raw = json.loads(saved_path.read_text(encoding="utf-8"))
    assert raw["thinking_level"] == "high"
    assert raw["models"][0]["context_window"] == 64_000
    assert raw["models"][0]["thinking_level"] == "medium"

    mgr = SessionManager(tmp_path, base_dir=tmp_path / "sess")
    rec = mgr.create_session("Plan session")
    rec.thinking_level = "high"
    rec.plan_mode = True
    rec.plan_items = [{"text": "Inspect code", "status": "done"}]
    mgr.save(rec)
    loaded = mgr.load(rec.id)
    assert loaded is not None
    assert loaded.thinking_level == "high"
    assert loaded.plan_mode is True
    assert loaded.plan_items == [{"text": "Inspect code", "status": "done"}]


def test_safety_blocks_malicious_meta_paths(tmp_path: Path):
    cp_id = SafetyManager.create_checkpoint(tmp_path, [])
    meta_path = tmp_path / ".ai_backups" / cp_id / "meta.json"
    meta_path.write_text(json.dumps({
        "timestamp": cp_id,
        "files": [{"path": "../outside.txt", "action": "delete_on_rollback"}],
    }), encoding="utf-8")
    outside = tmp_path.parent / "outside.txt"
    outside.write_text("keep", encoding="utf-8")
    ok, _ = SafetyManager.rollback(tmp_path)
    assert ok
    assert outside.read_text(encoding="utf-8") == "keep"


def test_safety_restore_file_single_and_unsafe(tmp_path: Path):
    f1 = tmp_path / "f1.txt"
    f2 = tmp_path / "f2.txt"
    f1.write_text("one", encoding="utf-8")
    cp1 = SafetyManager.create_checkpoint(tmp_path, [f1, f2], label="cp1")
    f1.write_text("two", encoding="utf-8")
    f2.write_text("created", encoding="utf-8")

    ok_bad, _ = SafetyManager.restore_file(tmp_path, "../escape.txt")
    assert not ok_bad

    ok1, msg1 = SafetyManager.restore_file(tmp_path, "f1.txt", cp1)
    assert ok1, msg1
    assert f1.read_text(encoding="utf-8") == "one"
    assert f2.read_text(encoding="utf-8") == "created"

    ok2, msg2 = SafetyManager.restore_file(tmp_path, "f2.txt")
    assert ok2, msg2
    assert not f2.exists()


def test_sessions_helpers_roundtrip_from_core(tmp_path: Path):
    from vazir.agent.loop import AgentState
    from vazir.agent.router import LLMMessage, ModelRouter
    from vazir.core.sessions import (
        SessionRecord,
        extract_user_prompt_text,
        session_to_state,
        state_to_session,
    )

    raw = "[AUTO CONTEXT MAP (depth=2)]\nproj/\n└── a.py\n\n[USER TASK]\nFix bug\n\n[ATTACHED FILE: a.py]\nx = 1"
    assert extract_user_prompt_text(raw) == "Fix bug"

    cfg = VazirConfig()
    router = ModelRouter(cfg.models)
    state = AgentState(messages=[
        LLMMessage(role="system", content="sys"),
        LLMMessage(role="user", content=raw),
    ])
    rec = SessionRecord(id="r1")
    state_to_session(rec, state, router, cfg)
    assert rec.title == "Fix bug"
    restored = session_to_state(rec, "sys")
    assert restored.messages[-1].content == raw


def test_doctor_ping_models(tmp_path: Path, monkeypatch):
    from vazir.agent.router import LLMResponse, ModelRouter
    from vazir.core.config import ModelConfig
    from vazir.tools.lsp import LSPManager

    monkeypatch.setenv("OPENAI_API_KEY", "ok")
    monkeypatch.setattr("vazir.core.doctor.discover_ollama_models", lambda *a, **kw: [])
    cfg = VazirConfig(models=[
        ModelConfig(name="oa", provider="openai", model="gpt-4.1", api_key_env="OPENAI_API_KEY"),
        ModelConfig(name="oll", provider="ollama", model="qwen2.5-coder:7b"),
    ])
    router = ModelRouter(cfg.models)
    monkeypatch.setattr(
        router,
        "_call_provider",
        lambda c, m, t=None, **kw: LLMResponse(model_name=c.name, provider=c.provider, model=c.model, content="OK"),
    )
    checks = run_doctor(tmp_path, cfg, router, LSPManager(tmp_path), ping=True)
    assert any(c.category == "ping" and c.status == "OK" and "oa" in c.message for c in checks)
    assert any(c.category == "ping" and c.status == "WARN" and "локальная Ollama не запущена" in c.message for c in checks)


def test_defaults_denied_commands_cooldown_and_budget_warn(tmp_path: Path, monkeypatch):
    from vazir.agent.loop import AgentLoop
    from vazir.agent.router import LLMResponse, ModelRouter
    from vazir.core.config import (
        DEFAULT_CLI_SYSTEM_PROMPT,
        DENIED_COMMAND_PATTERNS,
        ModelConfig,
    )
    from vazir.tools.runner import ExecutionRunner

    assert "CLI" in DEFAULT_CLI_SYSTEM_PROMPT
    assert "rm -rf /" in DENIED_COMMAND_PATTERNS

    ok_den, msg_den = ExecutionRunner.run_streaming("rm -rf /", tmp_path, auto_confirm=True)
    assert not ok_den and "dangerous command pattern" in msg_den

    monkeypatch.setenv("OPENAI_API_KEY", "ok")
    models = [
        ModelConfig(name="m1", provider="openai", model="gpt-4.1", api_key_env="OPENAI_API_KEY", priority=1),
        ModelConfig(name="m2", provider="openai", model="gpt-4.1-mini", api_key_env="OPENAI_API_KEY", priority=2),
    ]
    router = ModelRouter(models, cooldown_sec=60, max_retries=0)
    router.mark_cooldown("m1")
    assert [m.name for m in router.available_models()] == ["m2", "m1"]

    class _WarnRouter(ModelRouter):
        def __init__(self) -> None:
            super().__init__([])
            self._resps = [
                LLMResponse(model_name="m", provider="ollama", model="m", content="step1", cost_usd=0.85, tool_calls=[]),
            ]

        def chat(self, messages, tools=None, **kw):
            return self._resps.pop(0)

    cfg = VazirConfig(
        models=[ModelConfig(name="m", provider="ollama", model="m")],
        budget=load_config(tmp_path, include_user_config=False).budget,
    )
    cfg.budget.max_cost_usd = 1.0
    cfg.budget.budget_warn_ratio = 0.8
    cfg.project.auto_context_map = False
    cfg.project.auto_lsp_check = False

    events = []
    loop = AgentLoop(tmp_path, cfg, router=_WarnRouter(), on_event=lambda k, m: events.append((k, m)))
    ans, _ = loop.run("check budget warn")
    assert ans == "step1"
    assert any(k == "budget" and "80%+" in m for k, m in events)
