"""Тесты вкладки API-ключей (/api/keys/test), настроек и подсистемы авторства коммитов/PR."""

from __future__ import annotations

import io
import json
import subprocess
import threading
import urllib.error
import urllib.request
from pathlib import Path

from vazir.agent.loop import AgentLoop
from vazir.agent.router import LLMResponse, ModelRouter, ToolCall
from vazir.backlog import run_backlog
from vazir.core.config import AttributionConfig, ModelConfig, VazirConfig, load_config
from vazir.tools.git_commit_helper import PR_BADGE_FOOTER, format_commit_message
from vazir.tools.github import gh_create_pr
from vazir.tools.lsp import LSPManager
from vazir.ui import VazirUI
from vazir.web import create_web_server, get_web_static_dir


def _http_post(url: str, payload: dict, headers: dict[str, str] | None = None) -> tuple[int, dict]:
    data = json.dumps(payload).encode("utf-8")
    hdrs = {"Content-Type": "application/json", **(headers or {})}
    req = urllib.request.Request(url, data=data, headers=hdrs, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8") or "{}")


def test_format_commit_message_modes_and_dco():
    co_cfg = AttributionConfig(mode="co_author", dco_signoff=False)
    msg_co = format_commit_message("feat: add auth", co_cfg, user_name="Dev", user_email="dev@example.com")
    assert msg_co == (
        "feat: add auth\n\n"
        "Co-authored-by: Vazir AI <vazir-ai[bot]@users.noreply.github.com>"
    )

    stealth_cfg = AttributionConfig(mode="stealth", dco_signoff=True)
    msg_stealth = format_commit_message("fix: bug", stealth_cfg, user_name="Dev", user_email="dev@example.com")
    assert msg_stealth == "fix: bug"
    assert "Co-authored-by:" not in msg_stealth
    assert "Signed-off-by:" not in msg_stealth

    dco_cfg = AttributionConfig(mode="co_author", dco_signoff=True)
    msg_dco = format_commit_message("chore: ci", dco_cfg, user_name="Alice", user_email="alice@kernel.org")
    assert "Signed-off-by: Alice <alice@kernel.org>" in msg_dco
    assert "Co-authored-by: Vazir AI <vazir-ai[bot]@users.noreply.github.com>" in msg_dco


def test_gh_create_pr_badge_toggle(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: None)
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_test_token_12345678901234567890")
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(a[0], 0, stdout="feat/pr-test\n", stderr=""),
    )

    captured_bodies: list[str] = []

    def _fake_api(ep: str, **kw):
        if kw.get("method") == "POST" and "pulls" in ep:
            captured_bodies.append(str((kw.get("payload") or {}).get("body", "")))
            return True, {"html_url": "https://github.com/o/r/pull/10"}
        return True, {}

    monkeypatch.setattr("vazir.tools.github._gh_api_request", _fake_api)

    ok1, _ = gh_create_pr(
        "PR with badge",
        body="Summary",
        repo="o/r",
        root=tmp_path,
        confirm_fn=lambda _: True,
        attribution=AttributionConfig(mode="co_author", pr_badge=True),
    )
    assert ok1 and PR_BADGE_FOOTER in captured_bodies[0]

    ok2, _ = gh_create_pr(
        "PR without badge",
        body="Summary",
        repo="o/r",
        root=tmp_path,
        confirm_fn=lambda _: True,
        attribution=AttributionConfig(mode="co_author", pr_badge=False),
    )
    assert ok2 and "github.com/UmarArab1/vazir" not in captured_bodies[1]

    ok3, _ = gh_create_pr(
        "PR stealth",
        body="Summary",
        repo="o/r",
        root=tmp_path,
        confirm_fn=lambda _: True,
        attribution=AttributionConfig(mode="stealth", pr_badge=True),
    )
    assert ok3 and "github.com/UmarArab1/vazir" not in captured_bodies[2]


def test_web_keys_test_endpoint_and_attribution_persistence(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))
    (tmp_path / "home").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("VAZIR_CONFIG_DIR", str(tmp_path / "cfg"))

    cfg = VazirConfig(models=[ModelConfig(name="local", provider="ollama", model="m")])
    router = ModelRouter(cfg.models)
    lsp = LSPManager(tmp_path)
    loop = AgentLoop(tmp_path, cfg, router=router, lsp=lsp)

    server, app, _ = create_web_server(tmp_path, cfg, router, lsp, loop, host="127.0.0.1", port=0)
    port = server.server_address[1]
    base = f"http://127.0.0.1:{port}"
    hdr = {"X-Vazir-Token": app.token}
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()

    try:
        class _FakeHttpResp(io.BytesIO):
            def __enter__(self): return self
            def __exit__(self, *a): self.close(); return False

        orig_urlopen = urllib.request.urlopen

        def _mock_urlopen(req, timeout=2.5):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            if "127.0.0.1" in url or "localhost" in url:
                return orig_urlopen(req, timeout=timeout)
            auth = req.headers.get("Authorization", "")
            if "valid-key" in auth:
                return _FakeHttpResp(json.dumps({"data": [{"id": "gpt-4.1"}, {"id": "gpt-4.1-mini"}]}).encode("utf-8"))
            raise urllib.error.HTTPError(url, 401, "Unauthorized", {}, io.BytesIO(b""))

        monkeypatch.setattr("vazir.core.setup_wizard.urllib.request.urlopen", _mock_urlopen)

        st_ok, data_ok = _http_post(
            f"{base}/api/keys/test",
            {"provider": "openai", "api_key": "valid-key"},
            headers=hdr,
        )
        assert st_ok == 200 and data_ok["ok"] is True
        assert data_ok["models_count"] == 2

        st_401, data_401 = _http_post(
            f"{base}/api/keys/test",
            {"provider": "openai", "api_key": "bad-key"},
            headers=hdr,
        )
        assert st_401 == 200 and data_401["ok"] is False
        assert "401" in data_401["error"]

        st_attr, data_attr = _http_post(
            f"{base}/api/settings/attribution",
            {
                "mode": "bot",
                "pr_badge": False,
                "dco_signoff": True,
                "co_author_name": "Custom Bot",
                "co_author_email": "bot@example.org",
            },
            headers=hdr,
        )
        assert st_attr == 200 and data_attr["ok"] is True
        assert data_attr["attribution"]["mode"] == "bot"

        reloaded = load_config(tmp_path)
        assert reloaded.attribution.mode == "bot"
        assert reloaded.attribution.pr_badge is False
        assert reloaded.attribution.dco_signoff is True
        assert reloaded.attribution.co_author_name == "Custom Bot"
        assert reloaded.attribution.co_author_email == "bot@example.org"

        # Проверка UI-структуры settings.html
        settings_html = (get_web_static_dir() / "settings.html").read_text(encoding="utf-8")
        assert 'data-tab="keys"' in settings_html
        assert 'data-pane="keys"' in settings_html
        models_pane = settings_html.split('data-pane="models"', 1)[1].split("</section>", 1)[0]
        assert "provider-keys-grid" not in models_pane
    finally:
        app.close_streams()
        app.restore_loop_hooks()
        server.shutdown()
        server.server_close()


def test_backlog_commit_includes_co_author_and_stealth(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "dev@test.local"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Developer"], cwd=repo, check=True, capture_output=True)
    (repo / "app.py").write_text("X = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

    tdir = repo / ".ai" / "tickets"
    tdir.mkdir(parents=True)
    (tdir / "01-update.md").write_text("# Update X\n\nSet X = 2 in app.py\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "add ticket"], cwd=repo, check=True, capture_output=True)

    cfg = VazirConfig(models=[ModelConfig(name="m", provider="ollama", model="m")])
    cfg.project.auto_lsp_check = False
    cfg.project.auto_context_map = False
    cfg.attribution.mode = "co_author"
    cfg.attribution.dco_signoff = True

    class _TicketRouter(ModelRouter):
        def __init__(self) -> None:
            super().__init__(cfg.models)

        def chat_stream(self, messages, tools=None, **kw):
            if any(m.role == "tool" for m in messages):
                return LLMResponse(model_name="m", provider="ollama", model="m", content="Done")
            return LLMResponse(
                model_name="m",
                provider="ollama",
                model="m",
                tool_calls=[ToolCall(id="w1", name="write_file", arguments={"path": "app.py", "content": "X = 2\n"})],
            )

    router = _TicketRouter()
    lsp = LSPManager(repo)
    loop = AgentLoop(repo, cfg, router=router, lsp=lsp)
    ui = VazirUI(force_plain=True, enable_history=False)

    rc = run_backlog(repo, cfg, router, lsp, loop, ui)
    assert rc == 0

    body = subprocess.run(
        ["git", "log", "-1", "--pretty=%B", "vazir/01-update"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert "Co-authored-by: Vazir AI <vazir-ai[bot]@users.noreply.github.com>" in body
    assert "Signed-off-by: Developer <dev@test.local>" in body


    def test_github_device_flow_endpoints(tmp_path: Path, monkeypatch):
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))
        (tmp_path / "home").mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv("VAZIR_CONFIG_DIR", str(tmp_path / "cfg"))
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        monkeypatch.delenv("GEMINI_API_KEY", raising=False)
        monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)
        monkeypatch.delenv("GH_TOKEN", raising=False)

        cfg = VazirConfig(models=[ModelConfig(name="local", provider="ollama", model="m")])
        router = ModelRouter(cfg.models)
        lsp = LSPManager(tmp_path)
        loop = AgentLoop(tmp_path, cfg, router=router, lsp=lsp)

        server, app, _ = create_web_server(tmp_path, cfg, router, lsp, loop, host="127.0.0.1", port=0)
        port = server.server_address[1]
        base = f"http://127.0.0.1:{port}"
        hdr = {"X-Vazir-Token": app.token}
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()

        try:
            device_poll_calls = 0

            def _fake_gh_oauth(url: str, payload: dict, timeout: float = 10.0):
                nonlocal device_poll_calls
                if "device/code" in url:
                    return {
                        "device_code": "dev_code_12345",
                        "user_code": "WDJB-MJHT",
                        "verification_uri": "https://github.com/login/device",
                        "interval": 5,
                    }
                if "oauth/access_token" in url:
                    device_poll_calls += 1
                    if device_poll_calls == 1:
                        return {"error": "authorization_pending"}
                    return {"access_token": "ghu_test_token_approved_98765", "token_type": "bearer"}
                return {}

            monkeypatch.setattr("vazir.core.setup_wizard._github_oauth_post", _fake_gh_oauth)
            monkeypatch.setattr(
                "vazir.core.setup_wizard.test_provider_key",
                lambda prov, **kw: {"ok": True, "provider": prov, "message": "Подключение успешно (@octocat)"},
            )

            st_start, data_start = _http_post(f"{base}/api/auth/github/device/start", {}, headers=hdr)
            assert st_start == 200 and data_start["ok"] is True
            assert data_start["user_code"] == "WDJB-MJHT"
            assert data_start["device_code"] == "dev_code_12345"

            st_poll1, data_poll1 = _http_post(
                f"{base}/api/auth/github/device/poll",
                {"device_code": "dev_code_12345"},
                headers=hdr,
            )
            assert st_poll1 == 200 and data_poll1["status"] == "pending"

            st_poll2, data_poll2 = _http_post(
                f"{base}/api/auth/github/device/poll",
                {"device_code": "dev_code_12345"},
                headers=hdr,
            )
            assert st_poll2 == 200 and data_poll2["status"] == "approved"
        finally:
            app.close_streams()
            app.restore_loop_hooks()
            server.shutdown()
            server.server_close()
