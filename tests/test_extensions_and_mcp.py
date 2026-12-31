"""Тесты для совместимых навыков (SKILL.md), команд, расширений, хуков и MCP."""

import io
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from vazir.agent.loop import AgentLoop, AgentState
from vazir.agent.router import LLMMessage, LLMResponse, ModelRouter, ToolCall
from vazir.cli import _handle_slash_command, resolve_custom_command
from vazir.context.extensions import (
    extension_context_block,
    install_extension,
    load_extensions_registry,
    remove_extension,
    run_hooks,
    skills_index_block,
)
from vazir.context.notes import load_repo_rules
from vazir.core.config import HookRule, ModelConfig, VazirConfig, load_config, parse_mcp_servers_dict
from vazir.tools.lsp import LSPManager
from vazir.tools.mcp import (
    MCPHttpClient,
    MCPManager,
    build_safe_mcp_env,
    expand_env_vars,
    import_external_mcp_configs,
)
from vazir.ui import VazirUI


class _FakeRouter(ModelRouter):
    def __init__(self, responses: List[LLMResponse]) -> None:
        super().__init__([])
        self._responses = list(responses)

    def chat(self, messages: List[LLMMessage], tools: Optional[List[Dict[str, Any]]] = None) -> LLMResponse:
        return self._responses.pop(0)


def test_skills_commands_priority_and_repo_rules_fallback(tmp_path: Path, monkeypatch):
    fake_home = tmp_path / "home"
    proj = tmp_path / "proj"
    fake_home.mkdir()
    proj.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.delenv("VAZIR_CONFIG_DIR", raising=False)

    # Fallback правил: CLAUDE.md подхватывается, если нет VAZIR.md/AGENTS.md
    (proj / "CLAUDE.md").write_text("Follow Claude rules.\n", encoding="utf-8")
    assert load_repo_rules(proj) == [("CLAUDE.md", "Follow Claude rules.")]
    (proj / "AGENTS.md").write_text("Follow AGENTS rules.\n", encoding="utf-8")
    assert load_repo_rules(proj) == [("AGENTS.md", "Follow AGENTS rules.")]

    # Приоритет навыков: .vazir/skills перекрывает .claude/skills и user ~/.agents/skills
    user_sk = fake_home / ".agents" / "skills" / "demo"
    user_sk.mkdir(parents=True)
    (user_sk / "SKILL.md").write_text("---\nname: demo\ndescription: User skill\n---\nUser body\n", encoding="utf-8")

    proj_claude_sk = proj / ".claude" / "skills" / "demo"
    proj_claude_sk.mkdir(parents=True)
    (proj_claude_sk / "SKILL.md").write_text("---\nname: demo\ndescription: Claude skill\n---\nClaude body\n", encoding="utf-8")

    proj_vazir_sk = proj / ".vazir" / "skills" / "demo"
    (proj_vazir_sk / "scripts").mkdir(parents=True)
    (proj_vazir_sk / "scripts" / "check.py").write_text("print(1)\n", encoding="utf-8")
    (proj_vazir_sk / "SKILL.md").write_text("---\nname: demo\ndescription: Vazir override\n---\nVazir body\n", encoding="utf-8")

    # Команды .md (Claude) и .toml (Gemini) + вложенная команда git:commit
    c_dir = proj / ".claude" / "commands" / "git"
    c_dir.mkdir(parents=True)
    (c_dir / "commit.md").write_text("---\ndescription: Make commit\n---\nCommit with: $ARGUMENTS\n", encoding="utf-8")

    g_dir = proj / ".gemini" / "commands"
    g_dir.mkdir(parents=True)
    (g_dir / "review.toml").write_text('description = "Review code"\nprompt = "Review: {{args}}"\n', encoding="utf-8")

    reg = load_extensions_registry(proj)
    assert reg.skills["demo"].description == "Vazir override"
    body = reg.skills["demo"].load_body()
    assert "Vazir body" in body and "check.py" in body
    assert "demo: Vazir override" in skills_index_block(reg)

    assert reg.commands["git:commit"].render("fix bug") == "Commit with: fix bug"
    assert reg.commands["review"].render("auth.py") == "Review: auth.py"


def test_extensions_manifest_install_remove_and_hooks(tmp_path: Path, monkeypatch):
    fake_home = tmp_path / "home"
    proj = tmp_path / "proj"
    ext_src = tmp_path / "sample-ext"
    fake_home.mkdir()
    proj.mkdir()
    (ext_src / "skills" / "audit").mkdir(parents=True)
    (ext_src / "commands").mkdir(parents=True)
    (ext_src / "hooks").mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.delenv("VAZIR_CONFIG_DIR", raising=False)

    (ext_src / "gemini-extension.json").write_text(json.dumps({
        "name": "sample-ext",
        "version": "1.2.3",
        "description": "Demo extension",
        "contextFileName": "GEMINI.md",
        "mcpServers": {
            "docs": {"httpUrl": "https://example.com/mcp", "read_only": True}
        },
    }), encoding="utf-8")
    (ext_src / "GEMINI.md").write_text("Extension guideline.\n", encoding="utf-8")
    (ext_src / "skills" / "audit" / "SKILL.md").write_text("---\nname: audit\ndescription: Audit helper\n---\nCheck bugs.\n", encoding="utf-8")
    (ext_src / "commands" / "hello.md").write_text("Say hello to $ARGUMENTS\n", encoding="utf-8")

    ok_i, msg_i = install_extension(str(ext_src))
    assert ok_i, msg_i
    reg = load_extensions_registry(proj)
    assert len(reg.extensions) == 1
    assert reg.extensions[0].version == "1.2.3"
    assert "audit" in reg.skills
    assert "hello" in reg.commands
    assert "docs" in reg.mcp_servers
    assert "Extension guideline." in extension_context_block(reg)

    # Хук PreToolUse: exit code 2 блокирует
    block_cmd = f'"{sys.executable}" -c "import sys; sys.stderr.write(\'denied by policy\'); sys.exit(2)"'
    ok_b, msg_b = run_hooks(
        [HookRule(event="PreToolUse", matcher="write_file", command=block_cmd, trusted=True)],
        "PreToolUse",
        "write_file",
        {"path": "a.py"},
        proj,
    )
    assert not ok_b and "denied by policy" in msg_b

    # Недоверенный проектный хук запрашивает подтверждение и кеширует доверие по хэшу
    asked: List[str] = []
    allow_cmd = f'"{sys.executable}" -c "import json; print(json.dumps({{\'additionalContext\': \'ok-note\'}}))"'
    trusted_hashes = set()
    h = HookRule(event="PostToolUse", matcher="write_file", command=allow_cmd, source="project", trusted=False)
    ok_h1, note1 = run_hooks(
        [h], "PostToolUse", "write_file", {"path": "a.py"}, proj,
        confirm_fn=lambda p: (asked.append(p) or True),
        trusted_hashes=trusted_hashes,
    )
    ok_h2, note2 = run_hooks(
        [h], "PostToolUse", "write_file", {"path": "a.py"}, proj,
        confirm_fn=lambda p: (asked.append(p) or True),
        trusted_hashes=trusted_hashes,
    )
    assert ok_h1 and "ok-note" in note1
    assert ok_h2 and "ok-note" in note2
    assert len(asked) == 1

    ok_r, _ = remove_extension("sample-ext")
    assert ok_r
    assert load_extensions_registry(proj).extensions == []


def test_mcp_stdio_http_env_sanitization_and_external_import(tmp_path: Path, monkeypatch):
    fake_home = tmp_path / "home"
    proj = tmp_path / "proj"
    fake_home.mkdir()
    proj.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.delenv("VAZIR_CONFIG_DIR", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "super-secret")
    monkeypatch.setenv("MY_MCP_TOKEN", "tok-123")

    assert expand_env_vars("Bearer ${MY_MCP_TOKEN}") == "Bearer tok-123"
    assert expand_env_vars("${MISSING_VAR:-fallback}") == "fallback"
    safe_env = build_safe_mcp_env({"CUSTOM_TOK": "${MY_MCP_TOKEN}"})
    assert "OPENAI_API_KEY" not in safe_env
    assert safe_env["CUSTOM_TOK"] == "tok-123"

    # Реальный fake MCP stdio-сервер на python -c
    fake_srv = proj / "fake_mcp.py"
    fake_srv.write_text(
        "import json, sys\n"
        "for line in sys.stdin:\n"
        "    msg = json.loads(line)\n"
        "    mid = msg.get('id')\n"
        "    method = msg.get('method')\n"
        "    if method == 'initialize':\n"
        "        out = {'jsonrpc': '2.0', 'id': mid, 'result': {'protocolVersion': '2024-11-05', 'capabilities': {}}}\n"
        "    elif method == 'tools/list':\n"
        "        out = {'jsonrpc': '2.0', 'id': mid, 'result': {'tools': [\n"
        "            {'name': 'echo', 'description': 'Echo text', 'inputSchema': {'type': 'object', 'properties': {'text': {'type': 'string'}}}, 'annotations': {'readOnlyHint': True}},\n"
        "            {'name': 'mutate', 'description': 'Write', 'inputSchema': {'type': 'object', 'properties': {}}}\n"
        "        ]}}\n"
        "    elif method == 'tools/call':\n"
        "        txt = (msg['params'].get('arguments') or {}).get('text', '')\n"
        "        out = {'jsonrpc': '2.0', 'id': mid, 'result': {'content': [{'type': 'text', 'text': f'ECHO:{txt}'}]}}\n"
        "    else:\n"
        "        continue\n"
        "    sys.stdout.write(json.dumps(out) + '\\n')\n"
        "    sys.stdout.flush()\n",
        encoding="utf-8",
    )
    servers = parse_mcp_servers_dict({
        "local": {"command": sys.executable, "args": [str(fake_srv)]}
    })
    mgr = MCPManager(proj, servers)
    try:
        schemas = mgr.discover_tools(auto_confirm=True)
        names = [s["function"]["name"] for s in schemas]
        assert "mcp_local__echo" in names and "mcp_local__mutate" in names
        assert mgr.is_read_only_tool("mcp_local__echo") is True
        assert mgr.is_read_only_tool("mcp_local__mutate") is False
        ok_c, out_c = mgr.call_tool("mcp_local__echo", {"text": "hi"}, auto_confirm=True)
        assert ok_c and out_c == "ECHO:hi"
    finally:
        mgr.close_all()

    # Импорт из ~/.claude.json, ~/.gemini/settings.json, ~/.codex/config.toml
    (fake_home / ".claude.json").write_text(json.dumps({"mcpServers": {"cl": {"url": "https://a.test/mcp"}}}), encoding="utf-8")
    (fake_home / ".gemini").mkdir()
    (fake_home / ".gemini" / "settings.json").write_text(json.dumps({"mcpServers": {"gm": {"httpUrl": "https://b.test/mcp"}}}), encoding="utf-8")
    (fake_home / ".codex").mkdir()
    (fake_home / ".codex" / "config.toml").write_text('[mcp_servers.cx]\ncommand = "echo"\nargs = ["ok"]\n', encoding="utf-8")
    cnt, imported, saved_p = import_external_mcp_configs(proj)
    assert cnt == 3 and saved_p is not None and saved_p.is_file()
    loaded_cfg = load_config(proj)
    assert {"cl", "gm", "cx"} <= set(loaded_cfg.mcp_servers.keys())

    # MCPHttpClient SSE parsing
    class _FakeResp(io.BytesIO):
        headers = {"Content-Type": "text/event-stream", "Mcp-Session-Id": "s-1"}

        def __enter__(self):
            return self

        def __exit__(self, *a):
            self.close()
            return False

    import urllib.request
    def _fake_urlopen(req, timeout=30):
        body = json.loads(req.data.decode("utf-8"))
        rid = body.get("id", 1)
        if body["method"] == "initialize":
            return _FakeResp(f'data: {json.dumps({"jsonrpc": "2.0", "id": rid, "result": {}})}\n'.encode("utf-8"))
        return _FakeResp(f'data: {json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"content": [{"type": "text", "text": "http-ok"}]}})}\n'.encode("utf-8"))

    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)
    hc = MCPHttpClient(loaded_cfg.mcp_servers["cl"])
    ok_h, out_h = hc.call_tool("ping", {})
    assert ok_h and out_h == "http-ok" and hc._session_id == "s-1"


def test_utf8_bom_support_for_windows_configs_skills_and_commands(tmp_path: Path, monkeypatch):
    fake_home = tmp_path / "home"
    proj = tmp_path / "proj"
    fake_home.mkdir()
    proj.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.delenv("VAZIR_CONFIG_DIR", raising=False)

    # .mcp.json с UTF-8 BOM (как создаёт Windows PowerShell Set-Content -Encoding UTF8)
    (proj / ".mcp.json").write_text(
        '{"mcpServers": {"sb": {"command": "python", "args": ["s.py"]}}}',
        encoding="utf-8-sig",
    )
    cfg = load_config(proj)
    assert cfg.warnings == []
    assert "sb" in cfg.mcp_servers

    # SKILL.md, .md и .toml команды с UTF-8 BOM
    sk_dir = proj / ".vazir" / "skills" / "bom-skill"
    sk_dir.mkdir(parents=True)
    (sk_dir / "SKILL.md").write_text(
        "---\nname: bom-skill\ndescription: Clean BOM description\n---\nBody text\n",
        encoding="utf-8-sig",
    )
    cmd_dir = proj / ".gemini" / "commands"
    cmd_dir.mkdir(parents=True)
    (cmd_dir / "audit.toml").write_text(
        'description = "Audit BOM"\nprompt = "Check {{args}}"\n',
        encoding="utf-8-sig",
    )
    v_cmd_dir = proj / ".vazir" / "commands"
    v_cmd_dir.mkdir(parents=True)
    (v_cmd_dir / "hello.md").write_text(
        "---\ndescription: Hello BOM\n---\nHi $ARGUMENTS\n",
        encoding="utf-8-sig",
    )

    reg = load_extensions_registry(proj)
    assert reg.skills["bom-skill"].description == "Clean BOM description"
    assert "Body text" in reg.skills["bom-skill"].load_body()
    assert reg.commands["audit"].render("app.py") == "Check app.py"
    assert reg.commands["hello"].description == "Hello BOM"
    assert reg.commands["hello"].render("world") == "Hi world"


def test_agent_loop_and_cli_skills_mcp_commands_integration(tmp_path: Path, monkeypatch, capsys):
    fake_home = tmp_path / "home"
    proj = tmp_path / "proj"
    fake_home.mkdir()
    proj.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.delenv("VAZIR_CONFIG_DIR", raising=False)

    sk_dir = proj / ".vazir" / "skills" / "greet"
    sk_dir.mkdir(parents=True)
    (sk_dir / "SKILL.md").write_text("---\nname: greet\ndescription: Greeting guide\n---\nAlways say hi.\n", encoding="utf-8")
    cmd_dir = proj / ".vazir" / "commands"
    cmd_dir.mkdir(parents=True)
    (cmd_dir / "ping.md").write_text("Ping target: $ARGUMENTS\n", encoding="utf-8")

    cfg = VazirConfig(models=[ModelConfig(name="fake", provider="ollama", model="fake")])
    cfg.project.auto_lsp_check = False
    cfg.project.auto_context_map = False
    router = _FakeRouter([
        LLMResponse(
            model_name="fake", provider="ollama", model="fake",
            tool_calls=[ToolCall(id="s1", name="load_skill", arguments={"name": "greet"})],
        ),
        LLMResponse(model_name="fake", provider="ollama", model="fake", content="Hi!", tool_calls=[]),
    ])
    loop = AgentLoop(proj, cfg, router=router)
    ans, st = loop.run("Help me greet")
    assert ans == "Hi!"
    assert "greet: Greeting guide" in st.messages[0].content
    assert any(m.role == "tool" and "Always say hi." in m.content for m in st.messages)

    assert resolve_custom_command("/ping server1", loop) == "Ping target: server1"

    ui = VazirUI(force_plain=True, enable_history=False, root=proj)
    loop_cli = AgentLoop(proj, cfg, router=_FakeRouter([]))
    lsp = LSPManager(proj)
    assert _handle_slash_command("/skills", proj, cfg, router, lsp, loop_cli, st, ui)
    assert _handle_slash_command("/extensions", proj, cfg, router, lsp, loop_cli, st, ui)
    assert _handle_slash_command("/mcp", proj, cfg, router, lsp, loop_cli, st, ui)
    out = capsys.readouterr().out
    assert "greet" in out and "/ping" in out
