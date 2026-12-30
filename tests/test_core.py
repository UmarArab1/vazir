"""Тесты для vazir.core (security, safety, config)."""

import json
from pathlib import Path

from vazir.core.config import ensure_user_configs, load_config, save_models_config, save_prompts_config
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
