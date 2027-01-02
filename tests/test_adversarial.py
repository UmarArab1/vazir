"""Интеграционные тесты состязательного режима Red Team / Blue Team и исправления тикетов."""

from __future__ import annotations

import json
import subprocess
import threading
import time
import urllib.request
from pathlib import Path
from typing import List

from vazir.agent.adversarial import AdversarialResult, run_adversarial_duel
from vazir.agent.loop import AgentLoop, AgentState
from vazir.agent.router import LLMMessage, LLMResponse, ModelRouter, ToolCall
from vazir.agent.subagents import BUILTIN_ROLES, resolve_subagent_role, run_subagent_task
from vazir.backlog import run_backlog
from vazir.cli import _handle_slash_command, build_parser, run_single_task
from vazir.core.config import ModelConfig, VazirConfig
from vazir.tools.lsp import LSPManager
from vazir.ui import VazirUI
from vazir.web import create_web_server


def _init_git_repo(root: Path) -> str:
    subprocess.run(["git", "init"], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "adv@test.local"], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "AdvTest"], cwd=root, check=True, capture_output=True)
    (root / "pyproject.toml").write_text("[project]\nname='adv-demo'\n", encoding="utf-8")
    (root / "file_reader.py").write_text(
        "from pathlib import Path\n\n"
        "def read_user_file(base_dir: str, filename: str) -> str:\n"
        "    return (Path(base_dir) / filename).read_text(encoding='utf-8')\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=root, check=True, capture_output=True)
    return subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def test_adversary_role_registered_and_budget_capped(tmp_path: Path):
    assert "adversary" in BUILTIN_ROLES
    spec = BUILTIN_ROLES["adversary"]
    assert spec.tier == "primary"
    assert spec.read_only is False
    assert spec.max_steps == 8
    assert "write_file" in spec.allowed_tools
    assert "apply_patch" in spec.allowed_tools
    assert "run_command" in spec.allowed_tools

    cfg = VazirConfig(models=[ModelConfig(name="m", provider="ollama", model="m", tier="primary")])
    cfg.budget.max_cost_usd = 1.0
    cfg.project.auto_lsp_check = False
    cfg.project.auto_context_map = False

    seen_budgets: List[float] = []

    class _CheckBudgetRouter(ModelRouter):
        def __init__(self) -> None:
            super().__init__(cfg.models)

        def chat_stream(self, messages, tools=None, **kw):
            return LLMResponse(model_name="m", provider="ollama", model="m", content="No vulns", cost_usd=0.01)

    loop = AgentLoop(tmp_path, cfg, router=_CheckBudgetRouter())
    r_adv, err = resolve_subagent_role(loop, "red_team")
    assert not err and r_adv is not None and r_adv["name"] == "adversary"

    # Проверка жёстких ограничений области записи/команд и суб-бюджета <= 35%
    parent_state = AgentState(total_cost_usd=0.20)  # остаток 0.80 -> макс суб-бюджет 0.28
    sub_loop_budgets: List[float] = []
    orig_run = AgentLoop.run

    def _spy_run(self_loop, *a, **kw):
        sub_loop_budgets.append(self_loop.config.budget.max_cost_usd)
        seen_budgets.append(self_loop.config.budget.max_cost_usd)
        return orig_run(self_loop, *a, **kw)

    AgentLoop.run = _spy_run  # type: ignore[method-assign]
    try:
        ok, out, _ = run_subagent_task(loop, {"role": "adversary", "task": "audit"}, parent_state)
    finally:
        AgentLoop.run = orig_run  # type: ignore[method-assign]

    assert ok and "SUBAGENT adversary" in out
    assert len(seen_budgets) == 1
    assert seen_budgets[0] <= (0.80 * 0.35) + 1e-9

    # Попытка adversary записать в production-файл или выполнить произвольную shell-команду блокируется
    adv_loop = AgentLoop(
        tmp_path,
        cfg,
        router=ModelRouter(cfg.models),
        agent_label="adversary",
        write_scope_prefixes=("tests/adversarial",),
        command_prefixes_override=("pytest",),
    )
    res_w = adv_loop.dispatch_tool(
        ToolCall(id="w1", name="write_file", arguments={"path": "prod.py", "content": "x=1"}),
        state=AgentState(),
    )
    assert not res_w.ok and "tests/adversarial" in res_w.output

    res_c = adv_loop.dispatch_tool(
        ToolCall(id="c1", name="run_command", arguments={"command": "python -c 'print(1)'"}),
        state=AgentState(),
    )
    assert not res_c.ok and "тест-раннеры" in res_c.output


def test_adversarial_path_traversal_detected_and_hardened(tmp_path: Path):
    _init_git_repo(tmp_path)
    cfg = VazirConfig(models=[ModelConfig(name="p", provider="ollama", model="main", tier="primary")])
    cfg.project.auto_lsp_check = False
    cfg.project.auto_context_map = False

    events: List[tuple[str, str]] = []

    class _DuelRouter(ModelRouter):
        def __init__(self) -> None:
            super().__init__(cfg.models)
            self._adv_step = 0
            self._coder_step = 0

        def chat_stream(self, messages, tools=None, **kw):
            sys_txt = messages[0].content if messages else ""
            if "[SUBAGENT ROLE: adversary]" in sys_txt:
                self._adv_step += 1
                if self._adv_step == 1:
                    test_code = (
                        "from pathlib import Path\n"
                        "import pytest\n"
                        "from file_reader import read_user_file\n\n"
                        "def test_path_traversal_unix_and_windows(tmp_path: Path):\n"
                        "    base = tmp_path / 'sandbox'\n"
                        "    base.mkdir()\n"
                        "    (base / 'ok.txt').write_text('hello', encoding='utf-8')\n"
                        "    secret = tmp_path / 'etc' / 'passwd'\n"
                        "    secret.parent.mkdir()\n"
                        "    secret.write_text('root:x:0:0', encoding='utf-8')\n"
                        "    assert read_user_file(str(base), 'ok.txt') == 'hello'\n"
                        "    with pytest.raises(ValueError):\n"
                        "        read_user_file(str(base), '../etc/passwd')\n"
                        "    with pytest.raises(ValueError):\n"
                        "        read_user_file(str(base), '..\\\\..\\\\windows\\\\win.ini')\n"
                    )
                    return LLMResponse(
                        model_name="p",
                        provider="ollama",
                        model="main",
                        cost_usd=0.01,
                        tool_calls=[ToolCall(
                            id="adv1",
                            name="write_file",
                            arguments={"path": "tests/adversarial/test_redteam_file_reader.py", "content": test_code},
                        )],
                    )
                return LLMResponse(
                    model_name="p",
                    provider="ollama",
                    model="main",
                    cost_usd=0.005,
                    content="Обнаружен Path Traversal через ../ и ..\\.",
                )

            if "[SUBAGENT ROLE: coder]" in sys_txt:
                self._coder_step += 1
                if self._coder_step == 1:
                    safe_code = (
                        "from pathlib import Path\n\n"
                        "def read_user_file(base_dir: str, filename: str) -> str:\n"
                        "    if '\\\\' in filename:\n"
                        "        raise ValueError('Invalid path separator')\n"
                        "    base = Path(base_dir).resolve()\n"
                        "    target = (base / filename).resolve()\n"
                        "    if not target.is_relative_to(base):\n"
                        "        raise ValueError('Path traversal detected')\n"
                        "    return target.read_text(encoding='utf-8')\n"
                    )
                    return LLMResponse(
                        model_name="p",
                        provider="ollama",
                        model="main",
                        cost_usd=0.01,
                        tool_calls=[ToolCall(
                            id="cod1",
                            name="write_file",
                            arguments={"path": "file_reader.py", "content": safe_code},
                        )],
                    )
                return LLMResponse(
                    model_name="p",
                    provider="ollama",
                    model="main",
                    cost_usd=0.005,
                    content="Добавлена проверка resolve() и is_relative_to().",
                )

            return LLMResponse(model_name="p", provider="ollama", model="main", content="ok")

    loop = AgentLoop(tmp_path, cfg, router=_DuelRouter(), on_event=lambda k, m: events.append((k, m)))
    state = AgentState(messages=[LLMMessage(role="system", content=loop._build_system_prompt())])
    res = run_adversarial_duel(
        loop,
        "Реализуй безопасное чтение файла пользователя read_user_file(base_dir, filename)",
        state,
        ["file_reader.py"],
        max_rounds=2,
    )
    assert isinstance(res, AdversarialResult)
    assert res.ok is True
    assert res.status == "hardened"
    assert res.rounds == 1
    assert res.adversarial_tests_path == "tests/adversarial/test_redteam_file_reader.py"
    assert (tmp_path / res.adversarial_tests_path).is_file()
    assert any(k == "adversarial" and '"status": "hardened"' in m for k, m in events)


def test_anti_cheat_guard_blocks_all_modifications_to_adversarial_tests(tmp_path: Path):
    adv_dir = tmp_path / "tests" / "adversarial"
    adv_dir.mkdir(parents=True)
    test_file = adv_dir / "test_redteam_auth.py"
    original_content = "def test_exploit():\n    assert False\n"
    test_file.write_text(original_content, encoding="utf-8")

    cfg = VazirConfig(models=[ModelConfig(name="m", provider="ollama", model="m")])
    cfg.project.auto_lsp_check = False
    cfg.project.auto_context_map = False
    loop = AgentLoop(tmp_path, cfg, router=ModelRouter(cfg.models))
    state = AgentState(active_adversarial_lock=True)

    expected_err = "Modifying adversarial test files is forbidden. Fix the production code to satisfy the test requirements."

    for call in (
        ToolCall(id="1", name="apply_patch", arguments={"path": "tests/adversarial/test_redteam_auth.py", "search": "assert False", "replace": "assert True"}),
        ToolCall(id="2", name="write_file", arguments={"path": "./tests/adversarial/test_redteam_auth.py", "content": "def test_exploit(): pass\n"}),
        ToolCall(id="3", name="replace_symbol", arguments={"path": "tests/adversarial/test_redteam_auth.py", "symbol": "test_exploit", "replacement": "def test_exploit():\n    assert True"}),
        ToolCall(id="4", name="delete_file", arguments={"path": "tests/adversarial/test_redteam_auth.py"}),
    ):
        res = loop.dispatch_tool(call, state=state)
        assert res.ok is False
        assert res.output == expected_err

    # Даже _preview_edit не должен пропускать на подтверждение
    need_ask, _, _ = loop._preview_edit(
        ToolCall(id="5", name="write_file", arguments={"path": "tests/adversarial/test_redteam_auth.py", "content": "hack"}),
        state=state,
    )
    assert need_ask is False
    assert test_file.read_text(encoding="utf-8") == original_content


def test_adversarial_breached_after_max_rounds_and_backlog_blocks_commit(tmp_path: Path):
    base_branch = _init_git_repo(tmp_path)
    tdir = tmp_path / ".ai" / "tickets"
    tdir.mkdir(parents=True)
    (tdir / "01-naive.md").write_text("# Add reader\n\nUpdate file_reader.py\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "add ticket"], cwd=tmp_path, check=True, capture_output=True)

    cfg = VazirConfig(models=[ModelConfig(name="p", provider="ollama", model="main")])
    cfg.project.auto_lsp_check = False
    cfg.project.auto_context_map = False

    class _BreachedRouter(ModelRouter):
        def __init__(self) -> None:
            super().__init__(cfg.models)
            self._main_n = 0
            self._adv_n = 0
            self._cod_n = 0

        def chat_stream(self, messages, tools=None, **kw):
            sys_txt = messages[0].content if messages else ""
            if "[SUBAGENT ROLE: adversary]" in sys_txt:
                self._adv_n += 1
                if self._adv_n == 1:
                    return LLMResponse(
                        model_name="p", provider="ollama", model="main",
                        tool_calls=[ToolCall(
                            id="a1", name="write_file",
                            arguments={
                                "path": "tests/adversarial/test_redteam_file_reader.py",
                                "content": "def test_always_exploitable():\n    assert 1 == 2, 'exploit reproduced'\n",
                            },
                        )],
                    )
                return LLMResponse(model_name="p", provider="ollama", model="main", content="Exploit stays open")

            if "[SUBAGENT ROLE: coder]" in sys_txt:
                self._cod_n += 1
                return LLMResponse(model_name="p", provider="ollama", model="main", content="Tried fixing")

            self._main_n += 1
            if self._main_n == 1:
                return LLMResponse(
                    model_name="p", provider="ollama", model="main",
                    tool_calls=[ToolCall(
                        id="m1", name="write_file",
                        arguments={"path": "file_reader.py", "content": "def read_user_file(b, f):\n    return ''\n"},
                    )],
                )
            return LLMResponse(model_name="p", provider="ollama", model="main", content="Implemented")

    router = _BreachedRouter()
    lsp = LSPManager(tmp_path)
    loop = AgentLoop(tmp_path, cfg, router=router, lsp=lsp)
    ui = VazirUI(force_plain=True, enable_history=False)

    rc = run_backlog(tmp_path, cfg, router, lsp, loop, ui, adversarial=True)
    assert rc == 1
    # После возврата на базовую ветку коммит не был создан в ветке тикета
    cur = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=tmp_path, capture_output=True, text=True).stdout.strip()
    assert cur == base_branch
    log_out = subprocess.run(["git", "log", "--oneline", "vazir/01-naive", "-n", "1"], cwd=tmp_path, capture_output=True, text=True).stdout
    assert "chore(backlog)" not in log_out


def test_cli_flags_slash_commands_and_web_restore(tmp_path: Path, monkeypatch, capsys):
    _init_git_repo(tmp_path)
    parser = build_parser()
    ns = parser.parse_args(["--adversarial", "check auth"])
    assert ns.adversarial is True
    ns_short = parser.parse_args(["-A", "backlog"])
    assert ns_short.adversarial is True

    cfg = VazirConfig(models=[ModelConfig(name="m", provider="ollama", model="m")])
    cfg.project.auto_lsp_check = False
    cfg.project.auto_context_map = False
    monkeypatch.setattr("vazir.cli.load_config", lambda *a, **kw: cfg)
    monkeypatch.setattr("vazir.cli.discover_ollama_models", lambda *a, **kw: [])

    class _CliRouter(ModelRouter):
        def chat_stream(self, messages, tools=None, **kw):
            sys_txt = messages[0].content if messages else ""
            if "[SUBAGENT ROLE: adversary]" in sys_txt:
                if not any(m.role == "tool" for m in messages):
                    return LLMResponse(
                        model_name="m", provider="ollama", model="m",
                        tool_calls=[ToolCall(
                            id="adv", name="write_file",
                            arguments={"path": "tests/adversarial/test_redteam_file_reader.py", "content": "def test_ok():\n    assert True\n"},
                        )],
                    )
                return LLMResponse(model_name="m", provider="ollama", model="m", content="Tested")
            if not any(m.role == "tool" for m in messages):
                return LLMResponse(
                    model_name="m", provider="ollama", model="m",
                    tool_calls=[ToolCall(
                        id="w", name="write_file",
                        arguments={"path": "file_reader.py", "content": "def read_user_file(b, f):\n    return b + f\n"},
                    )],
                )
            return LLMResponse(model_name="m", provider="ollama", model="m", content="Done")

    monkeypatch.setattr("vazir.cli._init_router", lambda *a, **kw: _CliRouter(cfg.models))
    ui = VazirUI(force_plain=True, enable_history=False)
    rc = run_single_task(tmp_path, ui, "check", json_output=True, adversarial=True)
    assert rc == 0
    out_json = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out_json["adversarial"]["status"] == "hardened"

    # Slash-команда /adversarial и /duel
    loop = AgentLoop(tmp_path, cfg, router=_CliRouter(cfg.models))
    st = AgentState(messages=[LLMMessage(role="system", content="sys")])
    lsp = LSPManager(tmp_path)
    assert _handle_slash_command("/duel file_reader.py", tmp_path, cfg, loop.router, lsp, loop, st, ui) is True
    assert "HARDENED" in capsys.readouterr().out


def test_web_tickets_independent_from_index_and_adversarial_sse(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))
    (tmp_path / "home").mkdir(parents=True, exist_ok=True)
    _init_git_repo(tmp_path)
    tdir = tmp_path / ".ai" / "tickets"
    tdir.mkdir(parents=True)
    (tdir / "01-demo.md").write_text("# Demo ticket\n\nUpdate file_reader.py\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "add demo ticket"], cwd=tmp_path, check=True, capture_output=True)

    cfg = VazirConfig(models=[ModelConfig(name="m", provider="ollama", model="m")])
    cfg.project.auto_lsp_check = False
    cfg.project.auto_context_map = False

    class _WebTicketRouter(ModelRouter):
        def chat_stream(self, messages, tools=None, **kw):
            tool_msgs = [m for m in messages if m.role == "tool"]
            if not tool_msgs:
                # Специально запускаем команду вне белого списка, чтобы проверить подтверждение прямо из Tickets!
                return LLMResponse(
                    model_name="m", provider="ollama", model="m",
                    tool_calls=[ToolCall(id="cmd1", name="run_command", arguments={"command": "python --version"})],
                )
            if len(tool_msgs) == 1:
                return LLMResponse(
                    model_name="m", provider="ollama", model="m",
                    tool_calls=[ToolCall(
                        id="w1", name="write_file",
                        arguments={"path": "file_reader.py", "content": "def read_user_file(b, f):\n    return 'safe'\n"},
                    )],
                )
            return LLMResponse(model_name="m", provider="ollama", model="m", content="Ticket done")

    router = _WebTicketRouter(cfg.models)
    lsp = LSPManager(tmp_path)
    loop = AgentLoop(tmp_path, cfg, router=router, lsp=lsp)
    server, app, _ = create_web_server(tmp_path, cfg, router, lsp, loop, host="127.0.0.1", port=0)
    port = server.server_address[1]
    base = f"http://127.0.0.1:{port}"
    hdr = {"X-Vazir-Token": app.token}
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()

    try:
        # 1. Запускаем backlog БЕЗ открытой вкладки index.html
        req_run = urllib.request.Request(
            f"{base}/api/tickets/run",
            data=json.dumps({}).encode("utf-8"),
            headers={"Content-Type": "application/json", **hdr},
            method="POST",
        )
        with urllib.request.urlopen(req_run, timeout=5) as resp:
            assert resp.status == 202

        # Ждём появления pending_confirm (и проверяем, что он принадлежит __backlog__ и виден в /api/tickets!)
        confirm_id = None
        for _ in range(50):
            with urllib.request.urlopen(urllib.request.Request(f"{base}/api/tickets", headers=hdr), timeout=5) as r_tkt:
                payload = json.loads(r_tkt.read().decode("utf-8"))
                pc = payload.get("pending_confirm")
                if pc and pc.get("session_id") == "__backlog__":
                    confirm_id = pc["id"]
                    break
            time.sleep(0.1)
        assert confirm_id is not None

        # Подтверждаем прямо через /api/confirm (как делает tickets.js)
        req_conf = urllib.request.Request(
            f"{base}/api/confirm",
            data=json.dumps({"id": confirm_id, "choice": "allow"}).encode("utf-8"),
            headers={"Content-Type": "application/json", **hdr},
            method="POST",
        )
        with urllib.request.urlopen(req_conf, timeout=5) as r_c:
            assert r_c.status == 200

        # Ждём завершения backlog и проверяем, что логи шагов попали в /api/tickets и ветка создана
        done_payload = None
        for _ in range(80):
            with urllib.request.urlopen(urllib.request.Request(f"{base}/api/tickets", headers=hdr), timeout=5) as r_tkt:
                p = json.loads(r_tkt.read().decode("utf-8"))
                if not p.get("running") and p.get("last_exit_code") is not None:
                    done_payload = p
                    break
            time.sleep(0.1)
        assert done_payload is not None and done_payload["last_exit_code"] == 0
        log_text = "\n".join(e["message"] for e in done_payload["logs"])
        assert "tool_call" in log_text and "Коммит создан" in log_text

        # Проверяем, что чат-сессия index.html не загрязнена событиями бэклога
        assert len(app.state.messages) == 1

        # 2. Проверяем персистенцию adversarial событий для Web UI после перезагрузки страницы
        rec = app.persist_session()
        app._on_loop_event("adversarial", json.dumps({
            "kind": "adversarial", "round": 1, "phase": "attack", "role": "adversary", "message": "Testing SSRF",
        }))
        app._on_loop_event("adversarial", json.dumps({
            "kind": "adversarial", "round": 1, "status": "hardened", "vulns_blocked": 1, "message": "OK",
        }))
        with urllib.request.urlopen(urllib.request.Request(f"{base}/api/messages", headers=hdr), timeout=5) as r_m:
            m_data = json.loads(r_m.read().decode("utf-8"))
            assert len(m_data["adversarial_events"]) == 2
            assert m_data["adversarial_events"][1]["status"] == "hardened"
        assert rec.id
    finally:
        app.close_streams()
        app.restore_loop_hooks()
        server.shutdown()
        server.server_close()
