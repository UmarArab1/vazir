"""Тесты для vazir.agent (ModelRouter, streaming, AgentLoop, /undo) и CLI парсера."""

import io
import threading
import urllib.error
from pathlib import Path
from typing import Any, Dict, List, Optional

from vazir.agent.loop import AgentLoop, AgentState
from vazir.agent.router import LLMMessage, LLMResponse, ModelRouter, RouterError, TaskCancelled, ToolCall
from vazir.cli import _handle_slash_command, build_parser, run_interactive_tui
from vazir.core.config import DEFAULT_CLI_SYSTEM_PROMPT, BudgetConfig, ModelConfig, VazirConfig, default_models
from vazir.core.sessions import SessionRecord
from vazir.tools.lsp import LSPManager
from vazir.tui import session_to_state, state_to_session
from vazir.ui import VazirUI


class FakeRouter(ModelRouter):
    def __init__(self, responses: List[LLMResponse]) -> None:
        super().__init__([])
        self._responses = list(responses)

    def chat(self, messages: List[LLMMessage], tools: Optional[List[Dict[str, Any]]] = None) -> LLMResponse:
        return self._responses.pop(0)


class _FakeStreamResp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False


def test_agent_loop_executes_tools_emits_diff_and_undo_task(tmp_path: Path):
    (tmp_path / "existing.py").write_text("x = 1\n", encoding="utf-8")
    cfg = VazirConfig(
        models=[ModelConfig(name="fake", provider="ollama", model="fake")],
    )
    cfg.project.auto_lsp_check = False

    router = FakeRouter([
        LLMResponse(
            model_name="fake",
            provider="ollama",
            model="fake",
            content="Working",
            tool_calls=[
                ToolCall(id="1", name="write_file", arguments={"path": "./note.txt", "content": "hello\n"}),
                ToolCall(id="2", name="apply_patch", arguments={"path": "existing.py", "search": "x = 1", "replace": "x = 2"}),
            ],
        ),
        LLMResponse(
            model_name="fake",
            provider="ollama",
            model="fake",
            content="Skeleton check",
            tool_calls=[
                ToolCall(id="3", name="get_skeleton", arguments={"path": "existing.py"}),
            ],
        ),
        LLMResponse(
            model_name="fake",
            provider="ollama",
            model="fake",
            content="Done!",
            tool_calls=[],
        ),
    ])

    events = []
    tokens = []
    loop = AgentLoop(
        tmp_path,
        cfg,
        router=router,
        on_event=lambda k, m: events.append((k, m)),
        on_token=tokens.append,
    )
    answer, state = loop.run("Create note.txt and update existing.py")

    assert answer == "Done!"
    assert "".join(tokens) == "WorkingSkeleton checkDone!"
    assert state.modified_files == ["note.txt", "existing.py"]
    assert (tmp_path / "note.txt").read_text(encoding="utf-8") == "hello\n"
    assert (tmp_path / "existing.py").read_text(encoding="utf-8") == "x = 2\n"
    assert any(k == "diff" and "+x = 2" in m for k, m in events)
    assert len(state.undo_stack) == 1

    # Откат всей задачи целиком за один шаг
    ok, msg = loop.undo_last_task(state)
    assert ok, msg
    assert not (tmp_path / "note.txt").exists()
    assert (tmp_path / "existing.py").read_text(encoding="utf-8") == "x = 1\n"
    assert state.undo_stack == []


def test_agent_loop_handles_invalid_tool_args_and_trims_history(tmp_path: Path):
    cfg = VazirConfig(
        models=[ModelConfig(name="fake", provider="ollama", model="fake")],
        budget=BudgetConfig(max_context_tokens=120),
    )
    cfg.project.auto_lsp_check = False

    loop = AgentLoop(tmp_path, cfg, router=FakeRouter([]))
    res = loop.dispatch_tool(ToolCall(id="1", name="read_file", arguments={"path": "a.py", "start_line": "bad"}))
    assert not res.ok
    assert "start_line" in res.output

    state = AgentState(messages=[
        LLMMessage(role="system", content="sys"),
        LLMMessage(role="user", content="u1"),
        LLMMessage(role="assistant", content="a1", tool_calls=[ToolCall(id="t1", name="read_file", arguments={"path": "x"})]),
        LLMMessage(role="tool", tool_call_id="t1", name="read_file", content="X" * 2000),
        LLMMessage(role="user", content="u2"),
        LLMMessage(role="assistant", content="a2"),
    ])
    loop._trim_history(state.messages)
    assert state.messages[0].role == "system"
    assert state.messages[-1].content == "a2"


def test_router_anthropic_and_ollama_batch_plus_streaming(monkeypatch):
    captured: List[Dict[str, Any]] = []

    def fake_post(url: str, payload: Dict[str, Any], headers: Dict[str, str], timeout: int) -> Dict[str, Any]:
        captured.append(payload)
        if "messages" in url:
            return {"content": [{"type": "text", "text": "ok"}], "usage": {"input_tokens": 1, "output_tokens": 1}}
        return {"message": {"content": "ok"}, "prompt_eval_count": 1, "eval_count": 1}

    monkeypatch.setattr(ModelRouter, "_post_json", staticmethod(fake_post))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setenv("OPENAI_API_KEY", "test-openai")

    msgs = [
        LLMMessage(role="system", content="sys"),
        LLMMessage(role="user", content="go"),
        LLMMessage(
            role="assistant",
            content="",
            tool_calls=[
                ToolCall(id="c1", name="read_file", arguments={"path": "a.py"}),
                ToolCall(id="c2", name="read_file", arguments={"path": "b.py"}),
            ],
        ),
        LLMMessage(role="tool", tool_call_id="c1", name="read_file", content="A"),
        LLMMessage(role="tool", tool_call_id="c2", name="read_file", content="B"),
    ]

    anth = ModelRouter([ModelConfig(name="a", provider="anthropic", model="claude", api_key_env="ANTHROPIC_API_KEY")])
    anth.chat(msgs)
    anth_msgs = captured[0]["messages"]
    assert anth_msgs[-1]["role"] == "user"
    assert len(anth_msgs[-1]["content"]) == 2

    oll = ModelRouter([ModelConfig(name="o", provider="ollama", model="qwen")])
    oll.chat(msgs)
    oll_msgs = captured[1]["messages"]
    assert "tool_calls" in oll_msgs[2]
    assert oll_msgs[3]["tool_name"] == "read_file"

    # Проверка потокового OpenAI SSE (текст + фрагментированный tool_call)
    sse = (
        b'data: {"choices":[{"delta":{"content":"Hi "}}]}\n'
        b'data: {"choices":[{"delta":{"content":"there","tool_calls":[{"index":0,"id":"tc1","function":{"name":"read_file","arguments":"{\\"path\\": "}}]}}]}\n'
        b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"arguments":"\\"a.py\\"}"}}]}}]}\n'
        b'data: [DONE]\n'
    )
    monkeypatch.setattr(ModelRouter, "_open_stream", staticmethod(lambda *a, **kw: _FakeStreamResp(sse)))
    streamed_tokens: List[str] = []
    oa = ModelRouter([ModelConfig(name="oa", provider="openai", model="gpt", api_key_env="OPENAI_API_KEY")])
    resp = oa.chat_stream(msgs, on_token=streamed_tokens.append)
    assert "".join(streamed_tokens) == "Hi there"
    assert resp.content == "Hi there"
    assert resp.tool_calls == [ToolCall(id="tc1", name="read_file", arguments={"path": "a.py"})]


def test_cli_autonomous_parser():
    parser = build_parser()
    args_repl = parser.parse_args([])
    assert args_repl.task == []
    assert not args_repl.yes

    args_task = parser.parse_args([
        "--config", "vazir.json", "--model", "ollama-local", "--no-fallback", "-y", "--plain", "fix", "tests"
    ])
    assert args_task.config == "vazir.json"
    assert args_task.model == "ollama-local"
    assert args_task.no_fallback is True
    assert args_task.yes is True
    assert args_task.plain is True
    assert args_task.task == ["fix", "tests"]


def test_trim_history_preserves_valid_turn_structure(tmp_path: Path):
    cfg = VazirConfig(
        models=[ModelConfig(name="fake", provider="ollama", model="fake")],
        budget=BudgetConfig(max_context_tokens=150),
    )
    loop = AgentLoop(tmp_path, cfg, router=FakeRouter([]))
    msgs = [
        LLMMessage(role="system", content="sys"),
        LLMMessage(role="user", content="task"),
        LLMMessage(role="assistant", content="s1", tool_calls=[ToolCall(id="1", name="read_file", arguments={"path": "a"})]),
        LLMMessage(role="tool", tool_call_id="1", name="read_file", content="A" * 600),
        LLMMessage(role="assistant", content="s2", tool_calls=[ToolCall(id="2", name="read_file", arguments={"path": "b"})]),
        LLMMessage(role="tool", tool_call_id="2", name="read_file", content="B" * 600),
        LLMMessage(role="assistant", content="s3", tool_calls=[ToolCall(id="3", name="read_file", arguments={"path": "c"})]),
        LLMMessage(role="tool", tool_call_id="3", name="read_file", content="OK"),
    ]
    loop._trim_history(msgs)
    assert msgs[0].role == "system"
    assert msgs[1].role == "user"
    assert msgs[2].role != "tool"
    for i, m in enumerate(msgs):
        if m.role == "tool":
            assert i > 0 and msgs[i - 1].role in ("assistant", "tool")


def test_agent_loop_detection_and_scoped_verification(tmp_path: Path):
    (tmp_path / "app.py").write_text("x = 1\n", encoding="utf-8")
    cfg = VazirConfig(
        models=[ModelConfig(name="fake", provider="ollama", model="fake")],
        budget=BudgetConfig(max_steps=10),
    )
    cfg.project.auto_lsp_check = False
    cfg.project.verification_commands = ["python -c \"raise SystemExit(1)\""]

    bad_tc = ToolCall(id="p", name="apply_patch", arguments={"path": "app.py", "search": "missing", "replace": "y"})
    loop_router = FakeRouter([
        LLMResponse(model_name="fake", provider="ollama", model="fake", tool_calls=[bad_tc]),
        LLMResponse(model_name="fake", provider="ollama", model="fake", tool_calls=[bad_tc]),
        LLMResponse(model_name="fake", provider="ollama", model="fake", tool_calls=[bad_tc]),
    ])
    loop = AgentLoop(tmp_path, cfg, router=loop_router, auto_confirm=True)
    ans, st = loop.run("bad patch")
    assert "зацикливание" in ans
    assert any(m.role == "tool" and "[LOOP HINT]" in m.content for m in st.messages)

    cfg2 = VazirConfig(models=[ModelConfig(name="fake", provider="ollama", model="fake")])
    cfg2.project.auto_lsp_check = False
    verify_calls: List[str] = []
    loop2 = AgentLoop(tmp_path, cfg2, router=FakeRouter([
        LLMResponse(model_name="fake", provider="ollama", model="fake", content="Answer only", tool_calls=[]),
    ]))
    loop2.run_verification = lambda: (verify_calls.append("ran") or True, "ok")  # type: ignore[method-assign]
    st_prev = AgentState(
        messages=[LLMMessage(role="system", content="sys")],
        modified_files=["app.py"],
    )
    cfg2.project.verification_commands = ["pytest"]
    ans2, _ = loop2.run("Explain app.py", state=st_prev)
    assert ans2 == "Answer only"
    assert verify_calls == []


def test_agent_loop_find_files_and_batch_edits_with_pinned_undo(tmp_path: Path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "m.py").write_text("a = 1\nb = 2\nc = 3\n", encoding="utf-8")
    cfg = VazirConfig(models=[ModelConfig(name="fake", provider="ollama", model="fake")])
    cfg.project.auto_lsp_check = False
    cfg.project.max_checkpoints = 1

    router = FakeRouter([
        LLMResponse(
            model_name="fake",
            provider="ollama",
            model="fake",
            tool_calls=[
                ToolCall(id="1", name="find_files", arguments={"pattern": "*.py", "path": "pkg"}),
                ToolCall(
                    id="2",
                    name="apply_patch",
                    arguments={
                        "path": "pkg/m.py",
                        "edits": [
                            {"search": "a = 1", "replace": "a = 10"},
                            {"search": "c = 3", "replace": "c = 30"},
                        ],
                    },
                ),
            ],
        ),
        LLMResponse(
            model_name="fake",
            provider="ollama",
            model="fake",
            tool_calls=[
                ToolCall(id="3", name="write_file", arguments={"path": "extra1.txt", "content": "1"}),
                ToolCall(id="4", name="write_file", arguments={"path": "extra2.txt", "content": "2"}),
            ],
        ),
        LLMResponse(model_name="fake", provider="ollama", model="fake", content="All done", tool_calls=[]),
    ])
    loop = AgentLoop(tmp_path, cfg, router=router)
    ans, state = loop.run("Batch edit and write")
    assert ans == "All done"
    assert (tmp_path / "pkg" / "m.py").read_text(encoding="utf-8") == "a = 10\nb = 2\nc = 30\n"
    assert "pkg/m.py" in state.messages[3].content or "pkg/m.py" in state.messages[2].content

    ok, msg = loop.undo_last_task(state)
    assert ok, msg
    assert (tmp_path / "pkg" / "m.py").read_text(encoding="utf-8") == "a = 1\nb = 2\nc = 3\n"
    assert not (tmp_path / "extra1.txt").exists()


def test_router_select_model_retry_and_client_error_no_fallback(monkeypatch):
    models = [
        ModelConfig(name="oa", provider="openai", model="gpt-4.1", api_key_env="OPENAI_API_KEY", cost_per_1k_input=0.002, cost_per_1k_output=0.008),
        ModelConfig(name="oll", provider="ollama", model="qwen", tier="fast"),
    ]
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    router = ModelRouter(models, retry_base_delay=0.0)
    ok, msg = router.select_model("oll")
    assert ok and "oll" in msg
    assert [m.name for m in router.available_models()] == ["oll", "oa"]

    router.allow_fallback = False
    assert [m.name for m in router.available_models()] == ["oll"]
    assert any("active" in ln for ln in router.status_lines())
    router.select_model("auto")
    router.allow_fallback = True

    captured_payloads: List[Dict[str, Any]] = []
    sse = (
        b'data: {"choices":[{"delta":{"content":"Hi"}}]}\n'
        b'data: {"choices":[],"usage":{"prompt_tokens":100,"completion_tokens":50}}\n'
        b'data: [DONE]\n'
    )

    def fake_open(url, payload, headers, timeout):
        captured_payloads.append(payload)
        return _FakeStreamResp(sse)

    monkeypatch.setattr(ModelRouter, "_open_stream", staticmethod(fake_open))
    resp = router.chat_stream([LLMMessage(role="user", content="hi")], on_token=lambda _: None)
    assert captured_payloads[0]["stream_options"] == {"include_usage": True}
    assert resp.input_tokens == 100 and resp.output_tokens == 50
    assert resp.cost_usd > 0

    attempts = {"n": 0}

    def flaky_open(url, payload, headers, timeout):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise urllib.error.HTTPError(url, 429, "Too Many Requests", {}, io.BytesIO(b"rate limit"))
        return _FakeStreamResp(b'data: {"choices":[{"delta":{"content":"Recovered"}}]}\ndata: [DONE]\n')

    monkeypatch.setattr(ModelRouter, "_open_stream", staticmethod(flaky_open))
    resp2 = router.chat_stream([LLMMessage(role="user", content="retry")], on_token=lambda _: None)
    assert attempts["n"] == 2
    assert resp2.content == "Recovered"

    called_urls: List[str] = []

    def bad_req(url, payload, headers, timeout):
        called_urls.append(url)
        raise urllib.error.HTTPError(url, 400, "Bad Request", {}, io.BytesIO(b"invalid schema"))

    monkeypatch.setattr(ModelRouter, "_open_stream", staticmethod(bad_req))
    try:
        router.chat([LLMMessage(role="user", content="bad")])
        assert False, "Expected RouterError on HTTP 400"
    except RouterError as e:
        assert "400" in str(e)
        assert len(called_urls) == 2

    called_urls.clear()
    router.allow_fallback = False
    try:
        router.chat([LLMMessage(role="user", content="bad")])
        assert False, "Expected RouterError with allow_fallback=False"
    except RouterError as e:
        assert "400" in str(e)
        assert len(called_urls) == 1


def test_cli_slash_commands_and_ctrl_c_in_repl(tmp_path: Path, monkeypatch, capsys):
    cfg = VazirConfig(models=[ModelConfig(name="local", provider="ollama", model="qwen")])
    router = ModelRouter(cfg.models)
    lsp = LSPManager(tmp_path)
    loop = AgentLoop(tmp_path, cfg, router=router)
    ui = VazirUI(force_plain=True, enable_history=False)
    state = AgentState(
        messages=[LLMMessage(role="system", content="sys"), LLMMessage(role="user", content="hi")],
        total_cost_usd=0.05,
        total_input_tokens=100,
        total_output_tokens=20,
        undo_stack=["cp1"],
    )

    assert _handle_slash_command("/model local", tmp_path, cfg, router, lsp, loop, state, ui)
    assert router.active_model == "local"
    assert _handle_slash_command("/cost", tmp_path, cfg, router, lsp, loop, state, ui)
    assert _handle_slash_command("/clear", tmp_path, cfg, router, lsp, loop, state, ui)
    assert len(state.messages) == 1
    assert state.total_cost_usd == 0.0
    assert state.undo_stack == ["cp1"]

    inputs = iter(["do task", "/exit"])
    monkeypatch.setattr(VazirUI, "prompt_input", lambda self, prompt_text="vazir> ": next(inputs))
    monkeypatch.setattr(AgentLoop, "run", lambda self, task, state=None, **kw: (_ for _ in ()).throw(KeyboardInterrupt()))
    run_interactive_tui(tmp_path, ui)
    out = capsys.readouterr().out
    assert "Задача прервана (Ctrl+C)" in out


def test_agent_loop_deps_cache_stale_guard_move_and_auto_context(tmp_path: Path):
    (tmp_path / "dep.py").write_text("def helper():\n    return 42\n", encoding="utf-8")
    (tmp_path / "main_mod.py").write_text("from dep import helper\n\ndef run():\n    return helper()\n", encoding="utf-8")
    cfg = VazirConfig(models=[ModelConfig(name="fake", provider="ollama", model="fake")])
    cfg.project.auto_lsp_check = False

    loop = AgentLoop(tmp_path, cfg, router=FakeRouter([]))
    st = AgentState(messages=[LLMMessage(role="system", content="sys")])

    # 1. get_skeleton с with_deps=True подтягивает локальный импорт
    skel_res = loop.dispatch_tool(ToolCall(id="s1", name="get_skeleton", arguments={"path": "main_mod.py", "with_deps": True}), state=st, step_idx=1)
    assert skel_res.ok
    assert "DEPENDENCY SKELETON: dep.py" in skel_res.output
    assert "def helper():" in skel_res.output

    # 2. read_file кешируется на неизменившемся файле
    r1 = loop.dispatch_tool(ToolCall(id="r1", name="read_file", arguments={"path": "dep.py"}), state=st, step_idx=1)
    assert r1.ok and "def helper():" in r1.output
    r2 = loop.dispatch_tool(ToolCall(id="r2", name="read_file", arguments={"path": "dep.py"}), state=st, step_idx=2)
    assert r2.ok and "не менялся со шага 1" in r2.output

    # 3. Stale-read guard блокирует apply_patch после внешнего изменения файла
    (tmp_path / "dep.py").write_text("def helper():\n    return 99\n", encoding="utf-8")
    stale = loop.dispatch_tool(ToolCall(id="p1", name="apply_patch", arguments={"path": "dep.py", "search": "return 99", "replace": "return 100"}), state=st, step_idx=3)
    assert not stale.ok and "перечитайте" in stale.output

    # 4. После перечитывания работает edit_lines и move_file + автоконтекст при run()
    r3 = loop.dispatch_tool(ToolCall(id="r3", name="read_file", arguments={"path": "dep.py"}), state=st, step_idx=3)
    assert r3.ok
    lr = loop.dispatch_tool(ToolCall(id="p2", name="apply_patch", arguments={"path": "dep.py", "start_line": 2, "end_line": 2, "replace": "    return 100"}), state=st, step_idx=3)
    assert lr.ok and "return 100" in (tmp_path / "dep.py").read_text(encoding="utf-8")

    run_router = FakeRouter([
        LLMResponse(model_name="fake", provider="ollama", model="fake", tool_calls=[
            ToolCall(id="m1", name="move_file", arguments={"path": "dep.py", "to": "pkg/dep2.py"}),
        ]),
        LLMResponse(model_name="fake", provider="ollama", model="fake", content="Moved", tool_calls=[]),
    ])
    loop2 = AgentLoop(tmp_path, cfg, router=run_router)
    ans, st2 = loop2.run("Move dep.py")
    assert ans == "Moved"
    assert "[AUTO CONTEXT MAP (depth=2)]" in st2.messages[1].content
    assert not (tmp_path / "dep.py").exists() and (tmp_path / "pkg/dep2.py").is_file()
    ok_u, _ = loop2.undo_last_task(st2)
    assert ok_u and (tmp_path / "dep.py").is_file() and not (tmp_path / "pkg/dep2.py").exists()


def test_router_tiers_anthropic_caching_and_fast_summarization(monkeypatch, tmp_path: Path):
    captured: List[Dict[str, Any]] = []

    def fake_post(url: str, payload: Dict[str, Any], headers: Dict[str, str], timeout: int) -> Dict[str, Any]:
        captured.append(payload)
        if "messages" in url:
            return {
                "content": [{"type": "text", "text": "ok"}],
                "usage": {"input_tokens": 10, "output_tokens": 5, "cache_read_input_tokens": 8},
            }
        return {"message": {"content": "- summarized step 1"}, "prompt_eval_count": 5, "eval_count": 3}

    monkeypatch.setattr(ModelRouter, "_post_json", staticmethod(fake_post))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "ak")

    models = [
        ModelConfig(name="main", provider="anthropic", model="claude", api_key_env="ANTHROPIC_API_KEY", tier="primary"),
        ModelConfig(name="fast-local", provider="ollama", model="qwen-small", tier="fast"),
    ]
    router = ModelRouter(models, selection_mode="fast")
    assert [m.name for m in router.available_models()] == ["fast-local", "main"]
    router.set_selection_mode("primary")
    assert [m.name for m in router.available_models()] == ["main", "fast-local"]

    tools = [{"type": "function", "function": {"name": "read_file", "description": "R", "parameters": {"type": "object"}}}]
    resp = router.chat([LLMMessage(role="system", content="sys"), LLMMessage(role="user", content="hi")], tools=tools)
    assert resp.cached_tokens == 8
    assert captured[0]["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert captured[0]["tools"][-1]["cache_control"] == {"type": "ephemeral"}

    cfg = VazirConfig(models=models, budget=BudgetConfig(max_context_tokens=90))
    loop = AgentLoop(tmp_path, cfg, router=router)
    msgs = [
        LLMMessage(role="system", content="sys"),
        LLMMessage(role="user", content="u1"),
        LLMMessage(role="assistant", content="a1 " + "X" * 400),
        LLMMessage(role="user", content="u2"),
        LLMMessage(role="assistant", content="a2"),
    ]
    loop._trim_history(msgs)
    assert any("summarized step 1" in m.content for m in msgs)


def test_cli_modes_prompts_sessions_and_parser(tmp_path: Path, monkeypatch):
    parser = build_parser()
    parsed = parser.parse_args(["--mode", "fast", "--prompt-mode", "custom", "--classic"])
    assert parsed.mode == "fast"
    assert parsed.prompt_mode == "custom"
    assert parsed.classic is True

    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.delenv("VAZIR_CONFIG_DIR", raising=False)

    cfg = VazirConfig(models=[ModelConfig(name="local", provider="ollama", model="qwen")])
    router = ModelRouter(cfg.models)
    lsp = LSPManager(tmp_path)
    loop = AgentLoop(tmp_path, cfg, router=router)
    ui = VazirUI(force_plain=True, enable_history=False)
    state = AgentState(messages=[LLMMessage(role="system", content="sys")])

    assert _handle_slash_command("/mode fast", tmp_path, cfg, router, lsp, loop, state, ui)
    assert router.selection_mode == "fast"
    assert _handle_slash_command("/prompt Custom sys prompt", tmp_path, cfg, router, lsp, loop, state, ui)
    assert state.prompt_mode == "custom"
    assert DEFAULT_CLI_SYSTEM_PROMPT in state.messages[0].content
    assert "Custom sys prompt" in state.messages[0].content
    assert _handle_slash_command("/config", tmp_path, cfg, router, lsp, loop, state, ui)
    assert _handle_slash_command("/new First", tmp_path, cfg, router, lsp, loop, state, ui)
    assert _handle_slash_command("/sessions", tmp_path, cfg, router, lsp, loop, state, ui)

    rec = SessionRecord(id="s1", title="S1", selection_mode="fast", prompt_mode="custom")
    state.messages.append(LLMMessage(role="user", content="test msg"))
    state_to_session(rec, state, router, cfg)
    restored = session_to_state(rec, "sys")
    assert restored.messages[-1].content == "test msg"
    assert restored.prompt_mode == "custom"


def test_router_provider_switch_priority_clean_error_and_cancel(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "gk")
    models = [
        ModelConfig(name="gem-2", provider="gemini", model="gemini-2.5-pro", api_key_env="GEMINI_API_KEY", priority=40),
        ModelConfig(name="gem-1", provider="gemini", model="gemini-2.5-flash", api_key_env="GEMINI_API_KEY", tier="fast", priority=20),
        ModelConfig(name="disabled-m", provider="gemini", model="old", api_key_env="GEMINI_API_KEY", enabled=False, priority=1),
        ModelConfig(name="oll", provider="ollama", model="qwen", priority=90),
    ]
    router = ModelRouter(models, retry_base_delay=0.0)
    assert [m.name for m in router.available_models()] == ["gem-1", "gem-2", "oll"]

    ok, msg = router.select_model("gemini")
    assert ok and "gemini" in msg
    router.allow_fallback = False
    assert [m.name for m in router.available_models()] == ["gem-1", "gem-2"]

    # Понятная ошибка для выключенной Ollama
    oll_router = ModelRouter([ModelConfig(name="oll", provider="ollama", model="qwen", base_url="http://localhost:11434")], max_retries=0)
    monkeypatch.setattr(
        ModelRouter,
        "_open_stream",
        staticmethod(lambda *a, **kw: (_ for _ in ()).throw(urllib.error.URLError(ConnectionRefusedError(10061, "refused")))),
    )
    try:
        oll_router.chat([LLMMessage(role="user", content="hi")])
        assert False, "Expected RouterError"
    except RouterError as e:
        assert "сервер Ollama не запущен" in str(e)

    # Отмена через cancel_event
    ev = threading.Event()
    ev.set()
    try:
        oll_router.chat([LLMMessage(role="user", content="hi")], cancel_event=ev)
        assert False, "Expected TaskCancelled"
    except TaskCancelled:
        pass


def test_agent_loop_mentions_cancel_and_confirm_edits(tmp_path: Path):
    (tmp_path / "helper.py").write_text("VAL = 1\n", encoding="utf-8")
    (tmp_path / ".env").write_text("SECRET=1\n", encoding="utf-8")
    cfg = VazirConfig(models=[ModelConfig(name="fake", provider="ollama", model="fake")])
    cfg.project.auto_lsp_check = False
    cfg.project.auto_context_map = False

    # @helper.py прикрепляется, @.env блокируется
    loop_m = AgentLoop(tmp_path, cfg, router=FakeRouter([
        LLMResponse(model_name="fake", provider="ollama", model="fake", content="OK", tool_calls=[]),
    ]))
    _, st_m = loop_m.run("Check @helper.py and @.env")
    assert "[ATTACHED FILE: helper.py]" in st_m.messages[1].content
    assert "SECRET=1" not in st_m.messages[1].content

    # Отмена через cancel_event
    ev = threading.Event()
    ev.set()
    ans_c, _ = loop_m.run("Cancelled", cancel_event=ev)
    assert "остановлена пользователем" in ans_c

    # --confirm-edits: skip -> allow -> allow_all
    choices = iter(["skip", "allow", "allow_all"])
    prompts: List[str] = []

    def _confirm(summary: str, diff: str) -> str:
        prompts.append(summary)
        return next(choices)

    edit_router = FakeRouter([
        LLMResponse(model_name="fake", provider="ollama", model="fake", tool_calls=[
            ToolCall(id="1", name="apply_patch", arguments={"path": "helper.py", "search": "VAL = 1", "replace": "VAL = 2"}),
        ]),
        LLMResponse(model_name="fake", provider="ollama", model="fake", tool_calls=[
            ToolCall(id="2", name="apply_patch", arguments={"path": "helper.py", "search": "VAL = 1", "replace": "VAL = 3"}),
        ]),
        LLMResponse(model_name="fake", provider="ollama", model="fake", tool_calls=[
            ToolCall(id="3", name="write_file", arguments={"path": "a.txt", "content": "A"}),
            ToolCall(id="4", name="write_file", arguments={"path": "b.txt", "content": "B"}),
        ]),
        LLMResponse(model_name="fake", provider="ollama", model="fake", content="Done", tool_calls=[]),
    ])
    loop_e = AgentLoop(tmp_path, cfg, router=edit_router, confirm_edits=True, edit_confirm_fn=_confirm)
    ans_e, _ = loop_e.run("Edit")
    assert ans_e == "Done"
    assert len(prompts) == 3  # 4-й вызов пошёл без запроса после allow_all
    assert (tmp_path / "helper.py").read_text(encoding="utf-8") == "VAL = 3\n"
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "A"
    assert (tmp_path / "b.txt").read_text(encoding="utf-8") == "B"


def test_cli_doctor_and_confirm_edits_flags(tmp_path: Path, monkeypatch, capsys):
    parser = build_parser()
    args = parser.parse_args(["--confirm-edits", "doctor"])
    assert args.confirm_edits is True
    assert args.task == ["doctor"]

    cfg = VazirConfig(models=[ModelConfig(name="local", provider="ollama", model="qwen")])
    router = ModelRouter(cfg.models)
    lsp = LSPManager(tmp_path)
    loop = AgentLoop(tmp_path, cfg, router=router)
    ui = VazirUI(force_plain=True, enable_history=False)
    state = AgentState(messages=[LLMMessage(role="system", content="sys")])

    monkeypatch.setattr("vazir.cli.discover_ollama_models", lambda *a, **kw: [])
    assert _handle_slash_command("/confirm-edits on", tmp_path, cfg, router, lsp, loop, state, ui)
    assert loop.confirm_edits is True
    assert _handle_slash_command("/confirm-edits off", tmp_path, cfg, router, lsp, loop, state, ui)
    assert loop.confirm_edits is False
    assert _handle_slash_command("/doctor", tmp_path, cfg, router, lsp, loop, state, ui)
    out = capsys.readouterr().out
    assert "Диагностика vazir (doctor):" in out


def test_textual_tui_model_select_visible_and_mentions_autocomplete(tmp_path: Path, monkeypatch):
    import asyncio
    from vazir.tui import HAS_TEXTUAL, VazirTextualApp

    if not HAS_TEXTUAL:
        return

    (tmp_path / "billing.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "receipt.py").write_text("y = 2\n", encoding="utf-8")
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.delenv("VAZIR_CONFIG_DIR", raising=False)
    monkeypatch.setattr("vazir.tui.discover_ollama_models", lambda *a, **kw: [])

    cfg = VazirConfig(models=[
        ModelConfig(name="gem-main", provider="gemini", model="gemini-3.8-flash", tier="primary"),
        ModelConfig(name="gem-fast", provider="gemini", model="gemini-2.5-flash", tier="fast"),
    ])
    app = VazirTextualApp(tmp_path, cfg, ModelRouter(cfg.models), LSPManager(tmp_path))

    async def _run():
        async with app.run_test(size=(110, 32)) as pilot:
            await pilot.pause()
            assert app.query_one("#mode-select").region.height >= 1
            assert app.query_one("#model-select").region.height >= 1
            assert app.query_one("#prompt-mode-btn").region.height >= 1

            inp = app.query_one("#prompt-input")
            inp.focus()
            await pilot.pause()
            await pilot.press(*"check @rec")
            await pilot.pause(0.1)
            ol = app.query_one("#mention-list")
            assert ol.display is True, (
                f"value={inp.value!r} cur={inp.cursor_position} "
                f"files={app._project_files!r} opts={ol.option_count} busy={app._busy}"
            )
            await pilot.press("tab")
            await pilot.pause(0.1)
            assert "@receipt.py " in inp.value
            assert ol.display is False

    asyncio.run(_run())


def test_cancel_mid_tool_calls_keeps_valid_history_and_sse_errors(tmp_path: Path, monkeypatch):
    (tmp_path / "a.txt").write_text("A", encoding="utf-8")
    cfg = VazirConfig(models=[ModelConfig(name="fake", provider="ollama", model="fake")])
    cfg.project.auto_lsp_check = False
    ev = threading.Event()

    class _CancelAfterFirstLoop(AgentLoop):
        def dispatch_tool(self, call: ToolCall, *, state: Optional[AgentState] = None, step_idx: int = 0):
            res = super().dispatch_tool(call, state=state, step_idx=step_idx)
            ev.set()
            return res

    router = FakeRouter([
        LLMResponse(
            model_name="fake",
            provider="ollama",
            model="fake",
            content="Running two tools",
            tool_calls=[
                ToolCall(id="tc_1", name="read_file", arguments={"path": "a.txt"}),
                ToolCall(id="tc_2", name="write_file", arguments={"path": "b.txt", "content": "B"}),
            ],
        )
    ])
    loop = _CancelAfterFirstLoop(tmp_path, cfg, router=router, close_lsp_on_finish=False)
    ans, st = loop.run("Read twice", cancel_event=ev)
    assert "остановлена" in ans
    tool_msgs = [m for m in st.messages if m.role == "tool"]
    assert [m.tool_call_id for m in tool_msgs] == ["tc_1", "tc_2"]
    assert "[cancelled by user]" in tool_msgs[1].content

    # SSE-ошибка в потоке OpenAI / Anthropic должна вызывать RouterError (а не пустой ответ)
    monkeypatch.setenv("OPENAI_API_KEY", "ok")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "ak")
    oa_sse = b'data: {"error":{"message":"rate limited"}}\n'
    monkeypatch.setattr(ModelRouter, "_open_stream", staticmethod(lambda *a, **kw: _FakeStreamResp(oa_sse)))
    oa_router = ModelRouter(
        [ModelConfig(name="oa", provider="openai", model="gpt-4.1", api_key_env="OPENAI_API_KEY")],
        max_retries=0,
    )
    try:
        oa_router.chat_stream([LLMMessage(role="user", content="hi")], on_token=lambda _: None)
        assert False, "Expected RouterError on OpenAI SSE error"
    except RouterError as e:
        assert "rate limited" in str(e)

    anth_sse = b'data: {"type":"error","error":{"message":"overloaded"}}\n'
    monkeypatch.setattr(ModelRouter, "_open_stream", staticmethod(lambda *a, **kw: _FakeStreamResp(anth_sse)))
    anth_router = ModelRouter(
        [ModelConfig(name="anth", provider="anthropic", model="claude", api_key_env="ANTHROPIC_API_KEY")],
        max_retries=0,
    )
    try:
        anth_router.chat_stream([LLMMessage(role="user", content="hi")], on_token=lambda _: None)
        assert False, "Expected RouterError on Anthropic SSE error"
    except RouterError as e:
        assert "overloaded" in str(e)


def test_cli_new_load_cost_sync_and_write_stale_guard(tmp_path: Path, monkeypatch, capsys):
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.delenv("VAZIR_CONFIG_DIR", raising=False)

    cfg = VazirConfig(models=[ModelConfig(name="local", provider="ollama", model="qwen")])
    cfg.project.auto_lsp_check = False
    router = ModelRouter(cfg.models)
    lsp = LSPManager(tmp_path)
    loop = AgentLoop(tmp_path, cfg, router=router)
    ui = VazirUI(force_plain=True, enable_history=False)

    (tmp_path / "f.py").write_text("v1\n", encoding="utf-8")
    st = AgentState(messages=[LLMMessage(role="system", content="sys")])
    r = loop.dispatch_tool(ToolCall(id="r1", name="read_file", arguments={"path": "f.py"}), state=st, step_idx=1)
    assert r.ok
    (tmp_path / "f.py").write_text("external\n", encoding="utf-8")
    w_stale = loop.dispatch_tool(
        ToolCall(id="w1", name="write_file", arguments={"path": "f.py", "content": "overwrite\n"}),
        state=st,
        step_idx=2,
    )
    assert not w_stale.ok and "перечитайте" in w_stale.output

    # Проверка /new, /load, /cost с total_steps
    from vazir.core.sessions import SessionManager
    mgr = SessionManager(tmp_path)
    rec = mgr.create_session("Saved")
    rec.total_steps = 4
    rec.total_input_tokens = 250
    rec.total_output_tokens = 80
    rec.total_cost_usd = 0.0123
    mgr.save(rec)

    assert _handle_slash_command(f"/load {rec.id}", tmp_path, cfg, router, lsp, loop, st, ui)
    assert st.total_steps == 4
    assert _handle_slash_command("/cost", tmp_path, cfg, router, lsp, loop, st, ui)
    cost_out = capsys.readouterr().out
    assert "4" in cost_out and "$0.0123" in cost_out

    assert _handle_slash_command("/new Fresh", tmp_path, cfg, router, lsp, loop, st, ui)
    assert st.total_steps == 0
    assert st.total_cost_usd == 0.0


def test_ux_model_selection_thinking_stream_and_ui_completer(tmp_path: Path, monkeypatch, capsys):
    monkeypatch.setenv("GEMINI_API_KEY", "gk")
    models = [
        ModelConfig(name="openai-default", provider="openai", model="gpt-4.1", api_key_env="OPENAI_API_KEY"),
        ModelConfig(name="gemini-default", provider="gemini", model="gemini-3.8-flash", api_key_env="GEMINI_API_KEY", priority=10),
        ModelConfig(name="gemini-flash-lite", provider="gemini", model="gemini-3.5-flash-lite", api_key_env="GEMINI_API_KEY", tier="fast", priority=20),
    ]
    router = ModelRouter(models)
    ready_rows, missing_notes = router.model_table_data()
    assert [r["name"] for r in ready_rows] == ["gemini-default", "gemini-flash-lite"]
    assert missing_notes == ["openai ($OPENAI_API_KEY)"]

    # Выбор по однозначной подстроке
    ok_sub, msg_sub = router.select_model("flash-lite")
    assert ok_sub and router.active_model == "gemini-flash-lite"
    assert "manual" in msg_sub

    # Выбор по номеру через /model 1
    cfg = VazirConfig(models=models)
    lsp = LSPManager(tmp_path)
    loop = AgentLoop(tmp_path, cfg, router=router)
    ui = VazirUI(force_plain=True, enable_history=False, root=tmp_path)
    state = AgentState(messages=[LLMMessage(role="system", content="sys")])
    monkeypatch.setattr("vazir.cli.discover_ollama_models", lambda *a, **kw: [])
    assert _handle_slash_command("/model 1", tmp_path, cfg, router, lsp, loop, state, ui)
    assert router.active_model == "gemini-default"

    # Автодополнение команд и @файлов в VazirUI (с описаниями и размерами для COLUMN-меню)
    (tmp_path / "billing.py").write_text("x = 1\n", encoding="utf-8")
    assert "/models" in ui._complete_token("/mod")
    assert "@billing.py" in ui._complete_token("@bil")
    cmd_items = ui._complete_items("/mod")
    assert any(ins == "/models" and desc for ins, _, desc in cmd_items)
    file_items = ui._complete_items("@bil")
    assert any(ins == "@billing.py " and "B" in desc for ins, _, desc in file_items)

    # Стриминг мыслей отдельно от основного ответа (Gemini + OpenAI reasoning_content)
    gem_sse = (
        b'data: {"candidates":[{"content":{"parts":[{"thought":true,"text":"plan "},{"text":"Answer"}]}}]}\n'
    )
    monkeypatch.setattr(ModelRouter, "_open_stream", staticmethod(lambda *a, **kw: _FakeStreamResp(gem_sse)))
    thoughts: List[str] = []
    tokens: List[str] = []
    gresp = router.chat_stream(
        [LLMMessage(role="user", content="hi")],
        on_token=tokens.append,
        on_thinking=thoughts.append,
    )
    assert "".join(thoughts) == "plan "
    assert "".join(tokens) == "Answer"
    assert gresp.thinking == "plan "

    monkeypatch.setenv("OPENAI_API_KEY", "ok")
    oa_sse = (
        b'data: {"choices":[{"delta":{"reasoning_content":"step1 "}}]}\n'
        b'data: {"choices":[{"delta":{"content":"Done"}}]}\n'
        b'data: [DONE]\n'
    )
    monkeypatch.setattr(ModelRouter, "_open_stream", staticmethod(lambda *a, **kw: _FakeStreamResp(oa_sse)))
    oa_router = ModelRouter([ModelConfig(name="oa", provider="openai", model="o3", api_key_env="OPENAI_API_KEY")])
    oa_thoughts: List[str] = []
    oa_tokens: List[str] = []
    oresp = oa_router.chat_stream(
        [LLMMessage(role="user", content="hi")],
        on_token=oa_tokens.append,
        on_thinking=oa_thoughts.append,
    )
    assert "".join(oa_thoughts) == "step1 "
    assert "".join(oa_tokens) == "Done"
    assert oresp.thinking == "step1 "

    # Вывод мыслей и ответа через VazirUI в plain-режиме
    ui.stream_thinking("step1")
    ui.end_thinking_stream()
    ui.stream_token("Done")
    ui.end_stream()
    out = capsys.readouterr().out
    assert "[Мысли модели]" in out and "step1" in out and "Done" in out


def test_session_title_ignores_auto_context_map_and_session_alias(tmp_path: Path, monkeypatch):
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.delenv("VAZIR_CONFIG_DIR", raising=False)

    cfg = VazirConfig(models=[ModelConfig(name="local", provider="ollama", model="qwen")])
    router = ModelRouter(cfg.models)
    lsp = LSPManager(tmp_path)
    loop = AgentLoop(tmp_path, cfg, router=router)
    ui = VazirUI(force_plain=True, enable_history=False)

    # Старый формат и новый формат [USER TASK] должны давать реальный заголовок запроса, а не имя каталога
    rec_old = SessionRecord(id="20261230_1")
    st_old = AgentState(messages=[
        LLMMessage(role="system", content="sys"),
        LLMMessage(role="user", content="[AUTO CONTEXT MAP (depth=2)]\nPROJECT CODE MAP: vazir | TOTAL FILES: 1\n\nvazir/\n└── a.py\n\nРеальный запрос пользователя"),
    ])
    state_to_session(rec_old, st_old, router, cfg)
    assert rec_old.title == "Реальный запрос пользователя"

    rec_new = SessionRecord(id="20261230_2")
    st_new = AgentState(messages=[
        LLMMessage(role="system", content="sys"),
        LLMMessage(role="user", content="[AUTO CONTEXT MAP (depth=2)]\n\nvazir/\n\n[USER TASK]\nПочини тесты"),
    ])
    state_to_session(rec_new, st_new, router, cfg)
    assert rec_new.title == "Почини тесты"

    from vazir.core.sessions import SessionManager
    mgr = SessionManager(tmp_path)
    saved = mgr.create_session("vazir/")
    saved.messages = [
        {"role": "user", "content": "[AUTO CONTEXT MAP (depth=2)]\n\nvazir/\n\nПочини баг"},
        {"role": "assistant", "content": "Готово, поправил."},
    ]
    mgr.save(saved)
    st = AgentState(messages=[LLMMessage(role="system", content="sys")])
    assert _handle_slash_command("/session", tmp_path, cfg, router, lsp, loop, st, ui)
    assert _handle_slash_command("/session 1", tmp_path, cfg, router, lsp, loop, st, ui)
    assert st.messages[-1].content == "Готово, поправил."
    assert mgr.load(saved.id).title == "Почини баг"
    assert _handle_slash_command("/history all", tmp_path, cfg, router, lsp, loop, st, ui)


def test_plan_mode_think_levels_compact_context_window_and_parallel_tools(tmp_path: Path, monkeypatch):
    # 1. Проверка thinkingConfig / thinking / reasoning_effort / think в запросах провайдеров
    captured: List[Dict[str, Any]] = []

    def fake_post(url: str, payload: Dict[str, Any], headers: Dict[str, str], timeout: int) -> Dict[str, Any]:
        captured.append(payload)
        if "generateContent" in url:
            return {"candidates": [{"content": {"parts": [{"text": "ok"}]}}]}
        if "messages" in url:
            return {"content": [{"type": "text", "text": "ok"}], "usage": {"input_tokens": 1, "output_tokens": 1}}
        if "/api/chat" in url:
            return {"message": {"content": "ok"}, "prompt_eval_count": 1, "eval_count": 1}
        return {"choices": [{"message": {"content": "ok"}}], "usage": {"prompt_tokens": 1, "completion_tokens": 1}}

    monkeypatch.setattr(ModelRouter, "_post_json", staticmethod(fake_post))
    monkeypatch.setenv("GEMINI_API_KEY", "gk")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "ak")
    monkeypatch.setenv("OPENAI_API_KEY", "ok")

    # Gemini 3.x / 4.x / Helium используют thinkingLevel (и всегда включают includeThoughts при auto)
    r_gem = ModelRouter([ModelConfig(name="g", provider="gemini", model="gemini-3.8-flash", api_key_env="GEMINI_API_KEY")], thinking_level="auto")
    r_gem.chat([LLMMessage(role="user", content="hi")])
    assert captured[-1]["generationConfig"]["thinkingConfig"] == {"includeThoughts": True}
    r_gem.set_thinking_level("medium")
    r_gem.chat([LLMMessage(role="user", content="hi")])
    assert captured[-1]["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "medium", "includeThoughts": True}
    r_gem.set_thinking_level("off")
    r_gem.chat([LLMMessage(role="user", content="hi")])
    assert captured[-1]["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "low", "includeThoughts": False}

    # Gemini Helium: thinkingLevel + minimal для off, без temperature
    r_hel = ModelRouter([ModelConfig(name="h", provider="gemini", model="gemini-helium", api_key_env="GEMINI_API_KEY")], thinking_level="off")
    r_hel.chat([LLMMessage(role="user", content="hi")])
    assert captured[-1]["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "minimal", "includeThoughts": False}
    assert "temperature" not in captured[-1]["generationConfig"]

    # Legacy Gemini 2.5 продолжает использовать thinkingBudget
    r_gem25 = ModelRouter([ModelConfig(name="g25", provider="gemini", model="gemini-2.5-flash", api_key_env="GEMINI_API_KEY")], thinking_level="medium")
    r_gem25.chat([LLMMessage(role="user", content="hi")])
    assert captured[-1]["generationConfig"]["thinkingConfig"] == {"thinkingBudget": 4096, "includeThoughts": True}
    r_gem25.set_thinking_level("off")
    r_gem25.chat([LLMMessage(role="user", content="hi")])
    assert captured[-1]["generationConfig"]["thinkingConfig"] == {"thinkingBudget": 0}

    r_anth = ModelRouter([ModelConfig(name="a", provider="anthropic", model="claude", api_key_env="ANTHROPIC_API_KEY", max_tokens=2048)], thinking_level="high")
    r_anth.chat([LLMMessage(role="user", content="hi")])
    assert captured[-1]["thinking"] == {"type": "enabled", "budget_tokens": 12288}
    assert captured[-1]["temperature"] == 1
    assert captured[-1]["max_tokens"] > 12288

    r_oa = ModelRouter([ModelConfig(name="o", provider="openai", model="o3", api_key_env="OPENAI_API_KEY")], thinking_level="high")
    r_oa.chat([LLMMessage(role="user", content="hi")])
    assert captured[-1]["reasoning_effort"] == "high"
    r_oa.set_thinking_level("off")
    r_oa.chat([LLMMessage(role="user", content="hi")])
    assert "reasoning_effort" not in captured[-1]

    r_oll = ModelRouter([ModelConfig(name="ol", provider="ollama", model="qwen", context_window=8192)], thinking_level="low")
    assert r_oll.active_context_window() == 8192
    r_oll.chat([LLMMessage(role="user", content="hi")])
    assert captured[-1]["think"] is True

    # 2. /plan (read-only), AGENTS.md, update_plan, ask_user, read_files и параллельные read-only вызовы
    (tmp_path / "AGENTS.md").write_text("Repo rule: stay minimal\n", encoding="utf-8")
    (tmp_path / "x.py").write_text("def alpha():\n    return 1\n", encoding="utf-8")
    (tmp_path / "y.py").write_text("def beta():\n    return 2\n", encoding="utf-8")

    cfg = VazirConfig(models=[ModelConfig(name="fake", provider="ollama", model="fake", context_window=10_000)])
    cfg.project.auto_lsp_check = False
    cfg.project.auto_context_map = False
    loop = AgentLoop(
        tmp_path,
        cfg,
        router=FakeRouter([
            LLMResponse(
                model_name="fake",
                provider="ollama",
                model="fake",
                tool_calls=[
                    ToolCall(id="r1", name="read_file", arguments={"path": "x.py"}),
                    ToolCall(id="r2", name="read_file", arguments={"path": "y.py"}),
                    ToolCall(id="w1", name="write_file", arguments={"path": "x.py", "content": "nope"}),
                    ToolCall(id="p1", name="update_plan", arguments={"items": [{"text": "Analyze", "status": "done"}]}),
                    ToolCall(id="q1", name="ask_user", arguments={"question": "Proceed?", "options": ["Yes", "No"]}),
                ],
            ),
            LLMResponse(model_name="fake", provider="ollama", model="fake", content="Plan ready", tool_calls=[]),
        ]),
        ask_fn=lambda q, opts: opts[0],
        plan_mode=True,
    )
    budget_loop = AgentLoop(tmp_path, cfg, router=ModelRouter(cfg.models))
    assert budget_loop._effective_context_budget() == 10_000
    ans, st = loop.run("Make a plan")
    assert ans == "Plan ready"
    assert "REPOSITORY RULES (AGENTS.md, read-only):" in st.messages[0].content
    assert "PLAN MODE" in st.messages[0].content
    assert (tmp_path / "x.py").read_text(encoding="utf-8") == "def alpha():\n    return 1\n"
    tool_by_id = {m.tool_call_id: m.content for m in st.messages if m.role == "tool"}
    assert "alpha" in tool_by_id["r1"] and "beta" in tool_by_id["r2"]
    assert "read-only" in tool_by_id["w1"]
    assert tool_by_id["q1"] == "Yes"
    assert st.plan_items == [{"text": "Analyze", "status": "done"}]

    # /plan, /think, /compact и --plan флаг
    assert build_parser().parse_args(["--plan"]).plan is True
    ui = VazirUI(force_plain=True, enable_history=False)
    lsp = LSPManager(tmp_path)
    assert _handle_slash_command("/plan off", tmp_path, cfg, loop.router, lsp, loop, st, ui)
    assert not loop.plan_mode
    assert _handle_slash_command("/think low", tmp_path, cfg, loop.router, lsp, loop, st, ui)
    assert loop.router.thinking_level == "low"
    st.messages.append(LLMMessage(role="tool", tool_call_id="big", name="read_file", content="Z" * 1000))
    assert _handle_slash_command("/compact", tmp_path, cfg, loop.router, lsp, loop, st, ui)
    assert any("compacted" in m.content for m in st.messages if m.role == "tool")


def test_router_gemini_function_calling_thought_signature_and_stream(monkeypatch):
    captured: List[Dict[str, Any]] = []
    captured_urls: List[str] = []
    captured_headers: List[Dict[str, str]] = []

    def fake_post(url: str, payload: Dict[str, Any], headers: Dict[str, str], timeout: int) -> Dict[str, Any]:
        captured_urls.append(url)
        captured_headers.append(headers)
        captured.append(payload)
        return {
            "candidates": [{
                "content": {
                    "role": "model",
                    "parts": [
                        {"thought": True, "text": "internal"},
                        {
                            "functionCall": {"name": "read_file", "args": {"path": "a.py"}},
                            "thoughtSignature": "sig_abc",
                        },
                    ],
                }
            }],
            "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 5, "thoughtsTokenCount": 2},
        }

    monkeypatch.setattr(ModelRouter, "_post_json", staticmethod(fake_post))
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("GOOGLE_API_KEY", "goog-fallback-key")

    assert any(m.provider == "gemini" for m in default_models())
    gem_cfg = ModelConfig(name="gem", provider="gemini", model="gemini-3.8-flash", api_key_env="GEMINI_API_KEY")
    assert gem_cfg.resolve_api_key() == "goog-fallback-key"

    router = ModelRouter([gem_cfg])
    msgs = [
        LLMMessage(role="system", content="sys prompt"),
        LLMMessage(role="user", content="read a.py and b.py"),
        LLMMessage(
            role="assistant",
            content="",
            tool_calls=[
                ToolCall(id="fc1", name="read_file", arguments={"path": "a.py"}, thought_signature="sig_prev"),
                ToolCall(id="fc2", name="read_file", arguments={"path": "b.py"}),
            ],
        ),
        LLMMessage(role="tool", tool_call_id="fc1", name="read_file", content="A"),
        LLMMessage(role="tool", tool_call_id="fc2", name="read_file", content="B"),
    ]
    tools = [{"type": "function", "function": {"name": "read_file", "description": "Read", "parameters": {"type": "object"}}}]

    resp = router.chat(msgs, tools=tools)
    assert captured_urls[0].endswith("/models/gemini-3.8-flash:generateContent")
    assert captured_headers[0]["x-goog-api-key"] == "goog-fallback-key"
    sent = captured[0]
    assert sent["systemInstruction"]["parts"][0]["text"] == "sys prompt"
    assert sent["tools"][0]["functionDeclarations"][0]["name"] == "read_file"
    assert sent["contents"][1]["parts"][0]["thoughtSignature"] == "sig_prev"
    assert len(sent["contents"][2]["parts"]) == 2
    assert sent["contents"][2]["parts"][0]["functionResponse"]["name"] == "read_file"
    assert resp.content == ""
    assert resp.input_tokens == 10
    assert resp.output_tokens == 7
    assert resp.tool_calls == [
        ToolCall(id="gemini_0", name="read_file", arguments={"path": "a.py"}, thought_signature="sig_abc")
    ]

    sse = (
        b'data: {"candidates":[{"content":{"parts":[{"thought":true,"text":"hmm"},{"text":"Hello "}]}}]}\n'
        b'data: {"candidates":[{"content":{"parts":[{"text":"Gemini!"}]}}],"usageMetadata":{"promptTokenCount":4,"candidatesTokenCount":3}}\n'
    )
    monkeypatch.setattr(ModelRouter, "_open_stream", staticmethod(lambda *a, **kw: _FakeStreamResp(sse)))
    streamed: List[str] = []
    sresp = router.chat_stream([LLMMessage(role="user", content="hi")], on_token=streamed.append)
    assert "".join(streamed) == "Hello Gemini!"
    assert sresp.content == "Hello Gemini!"
    assert (sresp.input_tokens, sresp.output_tokens) == (4, 3)
