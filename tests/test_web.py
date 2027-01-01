"""Тесты для локального Web UI, оптимизаций AgentLoop, CLI-полировки и backlog."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from pathlib import Path

from vazir.agent.loop import AgentLoop, AgentState
from vazir.agent.router import LLMMessage, LLMResponse, ModelRouter, ToolCall
from vazir.backlog import _list_tickets, _slugify, run_backlog
from vazir.core.config import ModelConfig, VazirConfig
from vazir.tools.lsp import LSPManager
from vazir.ui import VazirUI
from vazir.web import create_web_server


def _http_get(url: str, headers: dict[str, str] | None = None) -> tuple[int, str]:
    req = urllib.request.Request(url, headers=headers or {}, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", errors="replace")


def _http_post(url: str, payload: dict, headers: dict[str, str] | None = None) -> tuple[int, dict]:
    data = json.dumps(payload).encode("utf-8")
    hdrs = {"Content-Type": "application/json", **(headers or {})}
    req = urllib.request.Request(url, data=data, headers=hdrs, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8") or "{}")


def test_web_server_auth_static_and_api(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))
    (tmp_path / "home").mkdir(parents=True, exist_ok=True)
    (tmp_path / "hello.py").write_text("print('hi')\n", encoding="utf-8")

    cfg = VazirConfig(models=[ModelConfig(name="local", provider="ollama", model="qwen2.5-coder:7b")])
    router = ModelRouter(cfg.models)
    lsp = LSPManager(tmp_path)
    loop = AgentLoop(tmp_path, cfg, router=router, lsp=lsp)

    server, app, url = create_web_server(tmp_path, cfg, router, lsp, loop, host="127.0.0.1", port=0)
    port = server.server_address[1]
    base = f"http://127.0.0.1:{port}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        # 1. Без токена — 403
        code, _ = _http_get(f"{base}/api/sessions")
        assert code in (401, 403)
        code_root, _ = _http_get(f"{base}/")
        assert code_root in (401, 403)

        # 2. Чужой Origin — 403 даже с валидным токеном
        code_csrf, _ = _http_get(
            f"{base}/api/sessions?token={app.token}",
            headers={"Origin": "https://evil.example"},
        )
        assert code_csrf == 403

        # 3. Статика с валидным токеном
        hdr = {"X-Vazir-Token": app.token}
        for asset, marker in (
            ("/index.html", "vazir_logo/vazir_mark.svg"),
            ("/index.html", "composer-wrap"),
            ("/settings.html", 'viewBox="0 0 740 200"'),
            ("/settings.html", "settings-nav"),
            ("/tickets.html", "backlog-logs"),
            ("/tickets.js", "/api/tickets"),
            ("/search.html", "global-search-input"),
            ("/search.js", "/api/sessions/search"),
            ("/manifest.webmanifest", "vazir Web UI"),
            ("/vazir_logo/icons.svg", "icon-settings"),
            ("/vazir_logo/animations/animations.css", "vazirFadeSlideUp"),
            ("/common.js", "VazirCommon"),
            ("/settings.js", "settings-tab"),
            ("/styles.css", "--bg-base"),
            ("/render.js", "highlightCode"),
            ("/js/state.js", "VazirApp"),
            ("/js/sse.js", "EventSource"),
            ("/js/palette.js", "openPalette"),
            ("/js/chat.js", "flushNextQueued"),
            ("/js/files.js", "openTaskLogs"),
            ("/js/git.js", "openGitModal"),
            ("/js/viewer.js", "viewFile"),
            ("/app.js", "connectSSE"),
            ("/vazir_logo/vazir_mark.svg", "<svg"),
            ("/vazir_logo/vazir_app_icon.svg", "<svg"),
            ("/vazir_logo/vazir_banner.svg", "<svg"),
            ("/vazir_logo/vazir_cli_logo_animated.svg", "<svg"),
        ):
            st, body = _http_get(f"{base}{asset}", headers=hdr)
            assert st == 200, asset
            assert marker in body

        req_ico = urllib.request.Request(f"{base}/vazir_logo/favicon.ico", headers=hdr, method="GET")
        with urllib.request.urlopen(req_ico, timeout=5) as resp_ico:
            assert resp_ico.status == 200
            assert "icon" in (resp_ico.headers.get("Content-Type") or "").lower()

        st_root, body_root = _http_get(url)
        assert st_root == 200 and "chat-feed" in body_root

        # 4. Основные REST эндпоинты
        st_sess, body_sess = _http_get(f"{base}/api/sessions", headers=hdr)
        assert st_sess == 200 and json.loads(body_sess)["ok"] is True

        st_set, body_set = _http_get(f"{base}/api/settings", headers=hdr)
        assert st_set == 200 and json.loads(body_set)["settings"]["access_level"] == "repo"

        st_mod, body_mod = _http_get(f"{base}/api/models", headers=hdr)
        assert st_mod == 200 and json.loads(body_mod)["ok"] is True

        st_file, body_file = _http_get(f"{base}/api/file?path=hello.py", headers=hdr)
        assert st_file == 200 and "print('hi')" in json.loads(body_file)["content"]

        st_post_set, data_post_set = _http_post(
            f"{base}/api/settings",
            {"access_level": "host-read", "plan_mode": True, "thinking_level": "low", "persist": False},
            headers=hdr,
        )
        assert st_post_set == 200 and data_post_set["status"]["access_level"] == "host-read"
        assert data_post_set["status"]["plan_mode"] is True
        assert data_post_set["status"]["thinking_level"] == "low"

        # 5. Fork сессии, /api/messages, export, /api/compact, /api/undo и busy-guard
        app.state.messages.append(LLMMessage(role="user", content="первый шаг"))
        app.state.messages.append(LLMMessage(role="assistant", content="ответ 1"))
        st_msgs, body_msgs = _http_get(f"{base}/api/messages", headers=hdr)
        assert st_msgs == 200 and len(json.loads(body_msgs)["messages"]) == 2

        st_fork, data_fork = _http_post(f"{base}/api/sessions/fork", {"message_index": 1}, headers=hdr)
        assert st_fork == 200 and data_fork["ok"] is True
        assert data_fork["session"]["title"].startswith("Fork:")

        st_exp, body_exp = _http_get(
            f"{base}/api/sessions/{data_fork['session']['id']}/export?format=md",
            headers=hdr,
        )
        assert st_exp == 200 and "первый шаг" in json.loads(body_exp)["content"]

        st_cmp, data_cmp = _http_post(f"{base}/api/compact", {}, headers=hdr)
        assert st_cmp == 200 and data_cmp["ok"] is True

        st_undo, data_undo = _http_post(f"{base}/api/undo", {}, headers=hdr)
        assert st_undo == 400 and data_undo["ok"] is False

        # 6. Расширенные настройки, заметки, переименование сессии (PATCH) и git status
        st_full, body_full = _http_get(f"{base}/api/settings/full", headers=hdr)
        full_data = json.loads(body_full)
        assert st_full == 200 and full_data["budget"]["max_steps"] >= 1
        assert "hooks" in full_data["tools"]

        st_git, body_git = _http_get(f"{base}/api/git/status", headers=hdr)
        assert st_git in (200, 400) and "ok" in json.loads(body_git)

        # 7. Бэклог тикетов CRUD
        st_tc, data_tc = _http_post(
            f"{base}/api/tickets",
            {"title": "Test Ticket", "content": "Do something"},
            headers=hdr,
        )
        assert st_tc == 200 and data_tc["ok"] is True
        t_name = data_tc["filename"]
        st_tl, body_tl = _http_get(f"{base}/api/tickets", headers=hdr)
        assert st_tl == 200 and any(t["filename"] == t_name for t in json.loads(body_tl)["tickets"])

        req_tu = urllib.request.Request(
            f"{base}/api/tickets/{t_name}",
            data=json.dumps({"content": "# Updated\n\nNew details"}).encode("utf-8"),
            headers={"Content-Type": "application/json", **hdr},
            method="PATCH",
        )
        with urllib.request.urlopen(req_tu, timeout=5) as resp_tu:
            assert resp_tu.status == 200
            tu_data = json.loads(resp_tu.read().decode("utf-8"))
            assert any("New details" in t["content"] for t in tu_data["tickets"])

        st_br, body_br = _http_get(f"{base}/api/tickets/branches", headers=hdr)
        assert st_br == 200 and "branches" in json.loads(body_br)
        st_br_bad, _ = _http_get(f"{base}/api/tickets/branches/diff?branch=../main", headers=hdr)
        assert st_br_bad == 400

        st_tlog, _ = _http_get(f"{base}/api/tasks/missing_id/logs", headers=hdr)
        assert st_tlog == 404

        req_td = urllib.request.Request(f"{base}/api/tickets/{t_name}", headers=hdr, method="DELETE")
        with urllib.request.urlopen(req_td, timeout=5) as resp_td:
            assert resp_td.status == 200

        st_full_p, data_full_p = _http_post(
            f"{base}/api/settings/full",
            {"max_steps": 33, "custom_prompt": "Always verify", "persist": False},
            headers=hdr,
        )
        assert st_full_p == 200 and data_full_p["ok"] is True
        assert cfg.budget.max_steps == 33

        st_note_p, data_note_p = _http_post(f"{base}/api/notes", {"note": "Web UI note"}, headers=hdr)
        assert st_note_p == 200 and "Web UI note" in data_note_p["content"]

        st_notes, body_notes = _http_get(f"{base}/api/notes", headers=hdr)
        assert st_notes == 200 and "Web UI note" in json.loads(body_notes)["content"]

        req_patch = urllib.request.Request(
            f"{base}/api/sessions/{data_fork['session']['id']}",
            data=json.dumps({"title": "Renamed Web Session"}).encode("utf-8"),
            headers={"Content-Type": "application/json", **hdr},
            method="PATCH",
        )
        with urllib.request.urlopen(req_patch, timeout=5) as resp_patch:
            assert resp_patch.status == 200
            assert json.loads(resp_patch.read().decode("utf-8"))["session"]["title"] == "Renamed Web Session"

        # 8. Setup API (API-ключи, онбординг) и обновление моделей от провайдеров
        monkeypatch.setenv("VAZIR_CONFIG_DIR", str(tmp_path / "web_cfg"))
        monkeypatch.setattr("vazir.core.setup_wizard.discover_ollama_models", lambda *a, **kw: ["llama3.2:3b"])
        monkeypatch.setattr("vazir.core.setup_wizard.discover_cloud_models", lambda prov, key, **kw: ["gpt-4.1-test"] if prov == "openai" else [])

        st_su_g, body_su_g = _http_get(f"{base}/api/setup", headers=hdr)
        assert st_su_g == 200 and json.loads(body_su_g)["ok"] is True

        st_su_p, data_su_p = _http_post(
            f"{base}/api/setup",
            {
                "keys": {"OPENAI_API_KEY": "sk-test-web-1234567890abcdef"},
                "selection_mode": "smart",
                "access_level": "workspace",
                "confirm_edits": True,
                "refresh_models": True,
            },
            headers=hdr,
        )
        assert st_su_p == 200 and data_su_p["setup_needed"] is False
        assert data_su_p["status"]["selection_mode"] == "smart"
        assert any(m["model"] == "gpt-4.1-test" for m in data_su_p["models"])

        st_ref, data_ref = _http_post(f"{base}/api/models/refresh", {"persist": True}, headers=hdr)
        assert st_ref == 200 and data_ref["ok"] is True
        assert any(m["model"] == "llama3.2:3b" for m in data_ref["models"])

        # 9. Глобальный поиск сессий, полный путь и переключение воркспейса
        ws2 = tmp_path / "second_ws"
        ws2.mkdir()
        (ws2 / "mod2.py").write_text("VAL = 42\n", encoding="utf-8")

        st_srch, data_srch = _http_get(f"{base}/api/sessions/search?q=Renamed", headers=hdr)
        assert st_srch == 200
        parsed_srch = json.loads(data_srch)
        assert parsed_srch["total"] >= 1 and any(x["title"] == "Renamed Web Session" for x in parsed_srch["results"])

        st_brw, data_brw = _http_get(f"{base}/api/workspace/browse?path={tmp_path}", headers=hdr)
        assert st_brw == 200 and any(d["name"] == "second_ws" for d in json.loads(data_brw)["dirs"])

        st_sw, data_sw = _http_post(f"{base}/api/workspace/switch", {"path": str(ws2)}, headers=hdr)
        assert st_sw == 200 and data_sw["status"]["workspace_path"] == str(ws2.resolve())

        # 10. Персистенция событий субагентов (.events.jsonl), active_subagents и /api/resume
        rec_ev = app.persist_session()
        tc_ev = ToolCall(id="sub_ev_1", name="run_subagent", arguments={"role": "coder", "task": "Add feature"})
        app.state.messages.append(LLMMessage(role="assistant", content="", tool_calls=[tc_ev]))
        app._on_loop_event("tool_call", "Субагент [coder]: Add feature")
        app._on_loop_event("subagent", "[coder] старт: Add feature")
        assert len(app.snapshot_status()["active_subagents"]) == 1
        app._on_loop_event("subagent", "[coder] Прочитано: mod2.py")
        app._on_loop_event("subagent", "[coder] завершён (шагов=2, $0.0010)")
        assert app.snapshot_status()["active_subagents"] == []
        app.state.messages.append(LLMMessage(role="tool", tool_call_id="sub_ev_1", name="run_subagent", content="ok"))
        st_msgs_ev, body_msgs_ev = _http_get(f"{base}/api/messages", headers=hdr)
        assert st_msgs_ev == 200
        ev_msgs = json.loads(body_msgs_ev)["messages"]
        sub_tc = next(tc for m in ev_msgs for tc in (m.get("tool_calls") or []) if tc["id"] == "sub_ev_1")
        assert "Субагент [coder]: Add feature" in sub_tc["label"]
        assert any("Прочитано: mod2.py" in ln for ln in sub_tc["sub_logs"])

        # 11. Экспорт в интерактивный HTML и встроенная веб-консоль
        st_html, body_html = _http_get(f"{base}/api/sessions/current/export?format=html", headers=hdr)
        assert st_html == 200
        html_payload = json.loads(body_html)
        assert html_payload["format"] == "html" and "<!doctype html>" in html_payload["content"].lower()

        st_ch, data_ch = _http_post(f"{base}/api/console/run", {"command": "/help"}, headers=hdr)
        assert st_ch == 200 and data_ch["sync"] is True and "/cost" in data_ch["output"]

        st_cd, _ = _http_post(f"{base}/api/console/run", {"command": "rm -rf /"}, headers=hdr)
        assert st_cd == 403

        # Системная интерактивная shell-консоль (start -> input -> scrollback -> clear -> stop)
        st_cst, body_cst = _http_get(f"{base}/api/console/status", headers=hdr)
        assert st_cst == 200 and len(json.loads(body_cst)["shells"]) >= 1

        st_cs_start, data_cs_start = _http_post(f"{base}/api/console/start", {}, headers=hdr)
        assert st_cs_start == 200 and data_cs_start["running"] is True

        st_ci, _ = _http_post(f"{base}/api/console/input", {"data": "echo VAZIR_SYS_TERM_OK", "append_newline": True}, headers=hdr)
        assert st_ci == 200
        import time as _term_t
        saw_marker = False
        for _ in range(30):
            _, b_chk = _http_get(f"{base}/api/console/status", headers=hdr)
            if "VAZIR_SYS_TERM_OK" in json.loads(b_chk).get("scrollback", ""):
                saw_marker = True
                break
            _term_t.sleep(0.1)
        assert saw_marker

        st_cc, _ = _http_post(f"{base}/api/console/clear", {}, headers=hdr)
        assert st_cc == 200

        st_cs, data_cs = _http_post(f"{base}/api/console/stop", {}, headers=hdr)
        assert st_cs == 200 and data_cs["ok"] is True

        app._busy = True
        st_busy, _ = _http_post(f"{base}/api/sessions/new", {}, headers=hdr)
        assert st_busy == 409
        app._busy = False
    finally:
        app.close_streams()
        app.restore_loop_hooks()
        server.shutdown()
        server.server_close()


def test_prompt_cache_static_system_and_screenshot_cleanup(tmp_path: Path):
    captured_calls: list[list[LLMMessage]] = []

    class _SeqRouter(ModelRouter):
        def __init__(self) -> None:
            super().__init__([])
            self._n = 0

        def chat(self, messages, tools=None, **kw):
            captured_calls.append([LLMMessage(role=m.role, content=m.content, images=list(m.images)) for m in messages])
            self._n += 1
            if self._n == 1:
                return LLMResponse(
                    model_name="m",
                    provider="ollama",
                    model="m",
                    tool_calls=[ToolCall(id="t1", name="update_plan", arguments={"items": [{"text": "Шаг 1", "status": "in_progress"}, {"text": "Шаг 2", "status": "pending"}]})],
                )
            if self._n == 2:
                return LLMResponse(
                    model_name="m",
                    provider="ollama",
                    model="m",
                    tool_calls=[ToolCall(id="t2", name="update_plan", arguments={"items": [{"text": "Шаг 1", "status": "done"}, {"text": "Шаг 2", "status": "in_progress"}]})],
                )
            return LLMResponse(model_name="m", provider="ollama", model="m", content="готово")

    cfg = VazirConfig(models=[ModelConfig(name="m", provider="ollama", model="m")])
    cfg.project.auto_context_map = False
    cfg.project.auto_lsp_check = False
    events: list[tuple[str, str]] = []
    loop = AgentLoop(tmp_path, cfg, router=_SeqRouter(), on_event=lambda k, m: events.append((k, m)))
    st = AgentState(messages=[
        LLMMessage(role="system", content=loop._build_system_prompt()),
        LLMMessage(role="user", content="[Скриншот экрана]", images=[{"mime_type": "image/png", "data": "QUJD"}]),
    ])
    ans, st = loop.run("сделай план", state=st)
    assert ans == "готово"

    # System prompt (messages[0]) должен оставаться статичным без [CURRENT PLAN].
    assert "[CURRENT PLAN]" not in st.messages[0].content
    assert "[CURRENT PLAN]" not in captured_calls[1][0].content
    # Но модель всё равно получает [CURRENT PLAN] в хвосте запроса.
    assert any("[CURRENT PLAN]" in m.content for m in captured_calls[1][1:])
    # Base64 скриншот очищен после первого ответа модели.
    assert all(not m.images for m in st.messages)
    assert any("Скриншот экрана просмотрен на шаге" in m.content for m in st.messages)
    # Второй update_plan должен быть компактной строкой.
    plan_events = [m for k, m in events if k == "plan"]
    assert len(plan_events) == 2
    assert "\n" in plan_events[0]
    assert plan_events[1].startswith("✓ План 1/2:")


def test_ui_confirm_session_trust_taint_and_diff_truncation(monkeypatch):
    ui = VazirUI(force_plain=True, enable_history=False)
    ui.set_prompt_context(access_level="repo", untrusted_external=False)
    answers = iter(["s"])
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    assert ui.confirm_command("echo test-session") is True
    # Повторный вызов той же команды должен пройти без запроса input().
    monkeypatch.setattr("builtins.input", lambda _: (_ for _ in ()).throw(AssertionError("should not prompt")))
    assert ui.confirm_command("echo test-session") is True

    # При активном TAINT опция [s] блокируется.
    ui.set_prompt_context(access_level="repo", untrusted_external=True)
    monkeypatch.setattr("builtins.input", lambda _: "s")
    assert ui.confirm_command("echo test-session") is False

    long_new_diff = "\n".join(
        ["--- /dev/null", "+++ b/new_mod.py", "@@ -0,0 +1,40 @@"]
        + [f"+line_{i}" for i in range(40)]
    )
    trunc = ui._truncate_new_file_diff(long_new_diff)
    assert "... ещё 20 строк (см. /read new_mod.py)" in trunc


def test_web_static_icons_and_animations_integrity():
    import re
    from vazir.web import get_web_static_dir

    static_dir = get_web_static_dir()
    icons_svg = (static_dir / "vazir_logo" / "icons.svg").read_text(encoding="utf-8")
    defined_symbols = set(re.findall(r'<symbol\s+id="([^"]+)"', icons_svg))
    assert defined_symbols

    ref_re = re.compile(r'icons\.svg#(icon-[a-z0-9-]+)')
    icon_fn_re = re.compile(r'C\.icon\(\s*"([a-z0-9-]+)"')
    asset_re = re.compile(r'vazir_logo/((?:animations|icons/brand)/[a-zA-Z0-9_.-]+\.svg)')

    files_to_scan = (
    list(static_dir.glob("*.html"))
    + list((static_dir / "partials").glob("*.html"))
    + list(static_dir.glob("*.js"))
    + list((static_dir / "js").glob("*.js"))
)
    for fpath in files_to_scan:
        txt = fpath.read_text(encoding="utf-8")
        for sym in ref_re.findall(txt):
            assert sym in defined_symbols, f"{fpath.name}: missing symbol #{sym}"
        for name in icon_fn_re.findall(txt):
            assert f"icon-{name}" in defined_symbols, f"{fpath.name}: missing symbol #icon-{name}"
        for rel_asset in asset_re.findall(txt):
            assert (static_dir / "vazir_logo" / rel_asset).is_file(), f"{fpath.name}: missing asset {rel_asset}"


def test_backlog_helpers_and_empty_dir(tmp_path: Path):
    assert _slugify("Fix Login Bug #42!") == "fix-login-bug-42"
    assert _list_tickets(tmp_path / "missing") == []
    cfg = VazirConfig(models=[ModelConfig(name="m", provider="ollama", model="m")])
    router = ModelRouter(cfg.models)
    lsp = LSPManager(tmp_path)
    loop = AgentLoop(tmp_path, cfg, router=router, lsp=lsp)
    ui = VazirUI(force_plain=True, enable_history=False)
    assert run_backlog(tmp_path, cfg, router, lsp, loop, ui) == 0
