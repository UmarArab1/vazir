"""Тесты для новых возможностей: отмена стрима, секрет-редакция, субагенты, скиллы и GitHub-тулы."""

from __future__ import annotations

import io
import subprocess
import threading
import time
from pathlib import Path
from typing import List, Optional

from vazir.agent.loop import AgentLoop, AgentState
from vazir.agent.router import LLMMessage, LLMResponse, ModelRouter, TaskCancelled, ToolCall
from vazir.context.extensions import install_skill, load_extensions_registry, remove_skill
from vazir.core.config import ModelConfig, VazirConfig
from vazir.core.security import redact_secrets
from vazir.tools.fs import apply_patch
from vazir.tools.github import gh_alerts, gh_blob, gh_comment, gh_create_pr, gh_list, gh_pr, gh_run, gh_search
from vazir.tools.runner import ExecutionRunner


def test_security_redaction_and_runner_evasion_protection(tmp_path: Path):
    (tmp_path / ".env").write_text("DB_PASS=my_super_secret_pw_99\n", encoding="utf-8")
    raw = "API_KEY=sk-proj-abcdefghijklmnopqrstuvwxyz123456 DB=my_super_secret_pw_99 Bearer tok_ABCDEFGHIJKLMNOPQRSTUVWX"
    red = redact_secrets(raw, root=tmp_path)
    assert "abcdefghijklmnopqrstuvwxyz123456" not in red
    assert "my_super_secret_pw_99" not in red
    assert "ABCDEFGHIJKLMNOPQRSTUVWX" not in red
    assert "[REDACTED]" in red and "[REDACTED_ENV]" in red

    assert ExecutionRunner.is_denied("git -C /tmp reset --hard") is not None
    assert ExecutionRunner.is_denied("rm -rf /*") is not None
    assert ExecutionRunner.is_denied("git push origin main -f") is not None


def test_router_model_labels_gemini_stream_metrics_truncation_and_cancel(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "ok")
    monkeypatch.setenv("GEMINI_API_KEY", "gk")
    models = [
        ModelConfig(name="openai-default", provider="openai", model="gpt-4.1", api_key_env="OPENAI_API_KEY"),
        ModelConfig(name="gemini-default", provider="gemini", model="gemini-2.5-flash", api_key_env="GEMINI_API_KEY", tier="fast"),
    ]
    router = ModelRouter(models, max_retries=0)
    assert router.active_model_label() == "gpt-4.1"
    ok, msg = router.select_model("gpt-4.1")
    assert ok and "gpt-4.1" in msg

    # Gemini stream возвращает cached_tokens и thinking_tokens
    class _Stream(io.BytesIO):
        def __enter__(self): return self
        def __exit__(self, *a): self.close(); return False

    gem_sse = (
        b'data: {"candidates":[{"content":{"parts":[{"thought":true,"text":"t"},{"text":"ok"}]}}],'
        b'"usageMetadata":{"promptTokenCount":100,"candidatesTokenCount":10,"cachedContentTokenCount":60,"thoughtsTokenCount":15}}\n'
    )
    monkeypatch.setattr(ModelRouter, "_open_stream", staticmethod(lambda *a, **kw: _Stream(gem_sse)))
    gresp = router.chat_stream([LLMMessage(role="user", content="hi")], on_token=lambda _: None, tier_override="fast")
    assert gresp.cached_tokens == 60
    assert gresp.thinking_tokens == 15

    # Обрыв tool_calls по max_tokens не вешает cooldown и не падает
    trunc_sse = (
        b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"c1","function":{"name":"write_file","arguments":"{\\"path\\": "}}]}}]}\n'
        b'data: {"choices":[{"delta":{},"finish_reason":"length"}]}\n'
        b'data: [DONE]\n'
    )
    monkeypatch.setattr(ModelRouter, "_open_stream", staticmethod(lambda *a, **kw: _Stream(trunc_sse)))
    tresp = router.chat_stream([LLMMessage(role="user", content="write")], on_token=lambda _: None)
    assert tresp.tool_calls == []
    assert "max_tokens" in tresp.content
    assert not router.is_cooled_down("openai-default")

    # Мгновенная отмена зависшего стрима через закрытие потока
    class _HangingResp:
        def __init__(self) -> None:
            self.closed = threading.Event()
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def __iter__(self): return self
        def __next__(self) -> bytes:
            self.closed.wait(timeout=5.0)
            raise OSError("closed")
        def close(self) -> None:
            self.closed.set()

    hang = _HangingResp()
    monkeypatch.setattr(ModelRouter, "_open_stream", staticmethod(lambda *a, **kw: hang))
    ev = threading.Event()
    threading.Timer(0.1, ev.set).start()
    t0 = time.monotonic()
    try:
        router.chat_stream([LLMMessage(role="user", content="hang")], on_token=lambda _: None, cancel_event=ev)
        assert False, "Expected TaskCancelled"
    except TaskCancelled:
        assert (time.monotonic() - t0) < 1.5


def test_expand_mentions_line_range_symbol_and_blank_tolerant_patch(tmp_path: Path):
    f = tmp_path / "mod.py"
    f.write_text("def a():\n    return 1\n\ndef b():\n\n    return 2\n", encoding="utf-8")

    cfg = VazirConfig(models=[ModelConfig(name="m", provider="ollama", model="m")])
    loop = AgentLoop(tmp_path, cfg, router=ModelRouter(cfg.models))
    expanded = loop.expand_file_mentions("Check @mod.py:L1-L2 and @mod.py#b")
    assert "[ATTACHED FILE: mod.py:L1-L2]" in expanded
    assert "1 | def a():" in expanded
    assert "[ATTACHED FILE: mod.py#b (L4-L6)]" in expanded

    # Patch с разницей в пустых строках
    ok_p, _ = apply_patch(f, "def b():\n    return 2", "def b():\n    return 20")
    assert ok_p and "return 20" in f.read_text(encoding="utf-8")


def test_deferred_toolsets_and_subagents(tmp_path: Path):
    (tmp_path / "src.py").write_text("X = 1\n", encoding="utf-8")
    (tmp_path / ".vazir" / "agents").mkdir(parents=True)
    (tmp_path / ".vazir" / "agents" / "sec.md").write_text(
        "---\nname: sec\ndescription: Security auditor\ntier: fast\ntools: [read_file, grep]\nmax_steps: 4\n---\nCheck security.\n",
        encoding="utf-8",
    )
    cfg = VazirConfig(models=[
        ModelConfig(name="p", provider="ollama", model="main", tier="primary", priority=1),
        ModelConfig(name="f", provider="ollama", model="fast-m", tier="fast", priority=2),
    ])
    cfg.project.auto_lsp_check = False
    cfg.project.auto_context_map = False

    class _SubRouter(ModelRouter):
        def __init__(self) -> None:
            super().__init__(cfg.models)
            self.calls: List[Optional[str]] = []
        def chat_stream(self, messages, tools=None, *, tier_override=None, model_override=None, **kw):
            self.calls.append(tier_override)
            if tier_override == "fast":
                # Дочерний субагент не должен видеть run_subagent
                names = {t["function"]["name"] for t in (tools or [])}
                assert "run_subagent" not in names
                return LLMResponse(model_name="f", provider="ollama", model="fast-m", content="Found X=1", cost_usd=0.01)
            if len(self.calls) == 1:
                return LLMResponse(
                    model_name="p", provider="ollama", model="main", cost_usd=0.02,
                    tool_calls=[
                        ToolCall(id="e1", name="enable_toolset", arguments={"category": "net_ops"}),
                        ToolCall(id="s1", name="run_subagent", arguments={"task": "Inspect src.py", "role": "explorer"}),
                        ToolCall(id="s2", name="run_subagent", arguments={"task": "Audit", "role": "sec"}),
                    ],
                )
            return LLMResponse(model_name="p", provider="ollama", model="main", content="All clear", cost_usd=0.01)

    s_router = _SubRouter()
    loop = AgentLoop(tmp_path, cfg, router=s_router)
    # По умолчанию port_probe скрыт из активных схем
    base_names = {t["function"]["name"] for t in loop._active_tool_schemas(AgentState())}
    assert "port_probe" not in base_names
    assert "enable_toolset" in base_names and "run_subagent" in base_names

    ans, st = loop.run("Check repo")
    assert ans == "All clear"
    assert "net_ops" in st.enabled_toolsets
    assert "port_probe" in {t["function"]["name"] for t in loop._active_tool_schemas(st)}
    assert "fast" in s_router.calls
    assert st.total_cost_usd >= 0.04


def test_install_skill_and_remove_skill_with_filter(tmp_path: Path, monkeypatch):
    fake_home = tmp_path / "home"
    repo_src = tmp_path / "skills-repo"
    (repo_src / "skills" / "find-skills").mkdir(parents=True)
    (repo_src / "skills" / "other-skill").mkdir(parents=True)
    (repo_src / "skills" / "find-skills" / "SKILL.md").write_text(
        "---\nname: find-skills\ndescription: Find skills helper\n---\nInstructions\n",
        encoding="utf-8",
    )
    (repo_src / "skills" / "other-skill" / "SKILL.md").write_text(
        "---\nname: other-skill\ndescription: Other\n---\nOther\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.delenv("VAZIR_CONFIG_DIR", raising=False)

    ok, msg = install_skill(str(repo_src), skill_names=["find-skills"])
    assert ok and "find-skills" in msg and "other-skill" not in msg

    reg = load_extensions_registry(tmp_path)
    assert "find-skills" in reg.skills and "other-skill" not in reg.skills

    ok_rm, _ = remove_skill("find-skills")
    assert ok_rm
    assert "find-skills" not in load_extensions_registry(tmp_path).skills


def test_github_tools_and_rest_fallback(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: None)
    monkeypatch.setenv("GITHUB_TOKEN", "gh_tok_test")

    def _fake_api(ep: str, **kw):
        if "pulls/5/files" in ep:
            return True, [{"filename": "a.py", "status": "modified", "additions": 2, "deletions": 1}]
        if "pulls/5/comments" in ep:
            return True, [{"user": {"login": "alice"}, "path": "a.py", "line": 3, "body": "Fix typo"}]
        if "pulls/5" in ep and kw.get("accept", "").endswith(".diff"):
            return True, "--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-old\n+new"
        if "pulls/5" in ep:
            return True, {"number": 5, "state": "open", "title": "PR 5", "head": {"ref": "feat", "sha": "abc"}, "base": {"ref": "main"}, "user": {"login": "bob"}}
        if "check-runs" in ep:
            return True, {"check_runs": [{"name": "pytest", "conclusion": "success"}]}
        if "actions/runs" in ep and "jobs" not in ep:
            return True, {"workflow_runs": [{"id": 99, "name": "CI", "status": "completed", "conclusion": "failure", "head_branch": "main"}]}
        if "actions/runs/99/jobs" in ep:
            return True, {"jobs": [{"name": "test", "conclusion": "failure", "steps": [{"name": "Run pytest", "conclusion": "failure"}]}]}
        if "search/issues" in ep:
            return True, {"items": [{"number": 1, "state": "open", "title": "Bug", "html_url": "https://github.com/o/r/issues/1"}]}
        if "dependabot/alerts" in ep:
            return True, [{"number": 7, "security_advisory": {"severity": "high", "summary": "Vuln"}, "dependency": {"package": {"name": "pkg"}}}]
        if "contents/README.md" in ep:
            import base64
            return True, {"encoding": "base64", "content": base64.b64encode(b"# Hello").decode()}
        if "issues?state=open" in ep:
            return True, [{"number": 12, "state": "open", "title": "Need feature"}]
        return True, {"html_url": "https://github.com/o/r/issues/1"}

    monkeypatch.setattr("vazir.tools.github._gh_api_request", _fake_api)

    ok_pr, out_pr = gh_pr(5, repo="owner/repo")
    assert ok_pr and "Fix typo" in out_pr and "a.py:3" in out_pr and "+new" in out_pr
    ok_run, out_run = gh_run(repo="owner/repo")
    assert ok_run and "Run pytest: failure" in out_run
    ok_lst, out_lst = gh_list(repo="owner/repo")
    assert ok_lst and "#12" in out_lst
    ok_srch, out_srch = gh_search("Bug", repo="owner/repo")
    assert ok_srch and "#1" in out_srch
    ok_blb, out_blb = gh_blob("README.md", repo="owner/repo")
    assert ok_blb and "# Hello" in out_blb
    ok_al, out_al = gh_alerts(repo="owner/repo")
    assert ok_al and "pkg" in out_al

    # Записывающие тулы блокируются без confirm_fn
    ok_cm_no, _ = gh_comment(1, "hi", repo="owner/repo", confirm_fn=None)
    assert not ok_cm_no
    ok_cm_yes, out_cm = gh_comment(1, "hi", repo="owner/repo", confirm_fn=lambda _: True)
    assert ok_cm_yes and "github.com" in out_cm

    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(a[0], 0, stdout="feat\n", stderr=""),
    )
    ok_cpr, _ = gh_create_pr("My PR", repo="owner/repo", root=tmp_path, confirm_fn=lambda _: False)
    assert not ok_cpr
    ok_cpr2, out_cpr2 = gh_create_pr("My PR", repo="owner/repo", root=tmp_path, confirm_fn=lambda _: True)
    assert ok_cpr2 and "github.com" in out_cpr2


def test_access_aliases_smart_routing_steering_sse_replay_and_branch_ops(tmp_path: Path):
    from vazir.core.config import access_level_label, normalize_access_level
    from vazir.tools.lsp import LSPManager
    from vazir.web import WebAppState
    from vazir.web_handlers.tickets import delete_branch, merge_branch

    # 1. Нормализация новых и старых имён уровней доступа
    assert normalize_access_level("workspace") == "repo"
    assert normalize_access_level("inspect") == "host-read"
    assert normalize_access_level("full") == "full-control"
    assert normalize_access_level("repo") == "repo"
    assert access_level_label("repo") == "WORKSPACE"
    assert access_level_label("host-read") == "INSPECT"
    assert access_level_label("full-control") == "FULL"

    # 2. Гибридный smart роутинг и mid-turn steering
    (tmp_path / "f.py").write_text("x = 1\n", encoding="utf-8")
    models = [
        ModelConfig(name="p", provider="ollama", model="primary-m", tier="primary", priority=1),
        ModelConfig(name="f", provider="ollama", model="fast-m", tier="fast", priority=2),
    ]
    cfg = VazirConfig(models=models, selection_mode="smart")
    cfg.project.auto_lsp_check = False
    cfg.project.auto_context_map = False

    seen_tiers: List[Optional[str]] = []
    seen_steering: List[bool] = []

    class _SmartRouter(ModelRouter):
        def __init__(self) -> None:
            super().__init__(models, selection_mode="smart")
            self._n = 0

        def chat_stream(self, messages, tools=None, *, tier_override=None, **kw):
            seen_tiers.append(tier_override)
            seen_steering.append(any("[USER STEERING" in m.content for m in messages))
            self._n += 1
            if self._n == 1:
                loop.steer(st, "Не трогай другие файлы")
                return LLMResponse(
                    model_name="f", provider="ollama", model="fast-m",
                    tool_calls=[ToolCall(id="w1", name="write_file", arguments={"path": "f.py", "content": "x = 2\n"})],
                )
            return LLMResponse(model_name="p", provider="ollama", model="primary-m", content="done")

    s_router = _SmartRouter()
    assert s_router.next_model_info()["model"] == "primary-m"
    loop = AgentLoop(tmp_path, cfg, router=s_router)
    st = AgentState(messages=[LLMMessage(role="system", content="sys")], selection_mode="smart")
    ans, st = loop.run("edit f.py", state=st)
    assert ans == "done"
    assert seen_tiers == ["fast", "primary"]
    assert seen_steering[1] is True

    # 3. SSE Replay (Last-Event-ID) и per-session next_model_label
    lsp = LSPManager(tmp_path)
    app = WebAppState(tmp_path, cfg, s_router, lsp, loop, st)
    app.broadcast("token", {"text": "a"})
    app.broadcast("token", {"text": "b"})
    missed, stale = app.replay_events_since(1)
    assert not stale and len(missed) == 1 and missed[0][2]["text"] == "b"
    snap = app.snapshot_status()
    assert snap["access_label"] == "WORKSPACE"
    assert "next_model_label" in snap

    # 4. Merge (с проверкой чистого git status) и удаление ветки vazir/*
    repo = tmp_path / "gitproj"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@t.local"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True, capture_output=True)
    (repo / "base.txt").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
    base_br = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=repo, capture_output=True, text=True).stdout.strip()
    subprocess.run(["git", "checkout", "-b", "vazir/test-br"], cwd=repo, check=True, capture_output=True)
    (repo / "feat.txt").write_text("ok\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "feat"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "checkout", base_br], cwd=repo, check=True, capture_output=True)

    app_git = WebAppState(repo, cfg, s_router, LSPManager(repo), AgentLoop(repo, cfg, router=s_router))
    (repo / "dirty.txt").write_text("dirty\n", encoding="utf-8")
    code_dirty, _ = merge_branch(app_git, {"branch": "vazir/test-br"})
    assert code_dirty == 409
    (repo / "dirty.txt").unlink()
    code_ok, _ = merge_branch(app_git, {"branch": "vazir/test-br"})
    assert code_ok == 200 and (repo / "feat.txt").is_file()
    code_del, _ = delete_branch(app_git, {"branch": "vazir/test-br"})
    assert code_del == 200


def test_split_task_to_tickets_and_ssh_profiles(tmp_path: Path, monkeypatch):
    from vazir.backlog import split_task_to_tickets
    from vazir.tools.net import load_ssh_profiles, save_ssh_profile, ssh_exec
    from vazir.ui import VazirUI

    monkeypatch.setenv("VAZIR_CONFIG_DIR", str(tmp_path / "cfg"))
    ui = VazirUI(force_plain=True, enable_history=False)

    # 1. Декомпозиция через LLM (JSON)
    models = [ModelConfig(name="m", provider="ollama", model="m", tier="fast")]
    router = ModelRouter(models)
    monkeypatch.setattr(
        router,
        "_call_provider",
        lambda *a, **kw: LLMResponse(
            model_name="m",
            provider="ollama",
            model="m",
            content='[{"title": "Add auth", "body": "JWT middleware", "files": ["auth.py"]}, {"title": "Add tests", "body": "Unit tests", "files": ["test_auth.py"]}]',
        ),
    )
    ok_sp, created, _ = split_task_to_tickets(tmp_path, router, ui, "Implement auth system")
    assert ok_sp and len(created) == 2
    assert created[0].name.startswith("01-") and "JWT middleware" in created[0].read_text(encoding="utf-8")
    assert created[1].name.startswith("02-") and "test_auth.py" in created[1].read_text(encoding="utf-8")

    # 2. Fallback без модели по Markdown-списку
    ok_fb, created_fb, _ = split_task_to_tickets(tmp_path, None, ui, "- Update README\n- Fix typo")
    assert ok_fb and len(created_fb) == 2
    assert created_fb[0].name.startswith("03-")

    # 3. Именованные SSH-профили (.vazir/hosts.json) + ssh_exec
    ok_sv, _, hp = save_ssh_profile(tmp_path, "staging", "deploy@staging.example.com", port=2222, description="Staging")
    assert ok_sv and hp is not None and hp.is_file()
    profs = load_ssh_profiles(tmp_path)
    assert profs["staging"]["host"] == "staging.example.com"
    assert profs["staging"]["port"] == 2222

    seen_cmds: List[List[str]] = []
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/ssh" if name == "ssh" else None)

    def _fake_run(cmd, **kw):
        seen_cmds.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="uptime ok", stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_run)
    ok_sh, out_sh = ssh_exec("staging", "uptime", tmp_path, auto_confirm=True)
    assert ok_sh and out_sh == "uptime ok"
    assert "-p" in seen_cmds[0] and "2222" in seen_cmds[0]
    assert "deploy@staging.example.com" in seen_cmds[0]

    ok_den, _ = ssh_exec("staging", "rm -rf /", tmp_path, auto_confirm=True)
    assert not ok_den
