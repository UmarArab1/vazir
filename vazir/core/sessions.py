"""Управление сохранёнными сессиями для TUI-панели и команд /sessions, /new, /load."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional

from vazir.core.config import _atomic_write_text, user_config_dir

if TYPE_CHECKING:
    from vazir.agent.loop import AgentState
    from vazir.agent.router import ModelRouter
    from vazir.core.config import VazirConfig


@dataclass
class SessionRecord:
    """Сериализуемое состояние диалога и метаданных сессии."""

    id: str
    title: str = "Новая сессия"
    created_at: str = ""
    updated_at: str = ""
    workspace_path: str = ""
    workspace_name: str = ""
    messages: List[Dict[str, Any]] = field(default_factory=list)
    modified_files: List[str] = field(default_factory=list)
    undo_stack: List[str] = field(default_factory=list)
    undo_files: Dict[str, List[str]] = field(default_factory=dict)
    total_cost_usd: float = 0.0
    total_input_tokens: int = 0
    total_output_tokens: int = 0
    total_cached_tokens: int = 0
    total_thinking_tokens: int = 0
    cost_by_model: Dict[str, float] = field(default_factory=dict)
    total_steps: int = 0
    selection_mode: str = "auto"
    active_model: Optional[str] = None
    prompt_mode: str = "default"
    thinking_level: str = "auto"
    plan_mode: bool = False
    plan_items: List[Dict[str, str]] = field(default_factory=list)


def extract_user_prompt_text(raw: str) -> str:
    """Извлекает исходный запрос пользователя без служебных блоков автоконтекста и @файлов."""
    text = raw.split("\n\n[ATTACHED FILE:", 1)[0]
    if "[USER TASK]\n" in text:
        text = text.split("[USER TASK]\n", 1)[1]
    elif text.startswith("[AUTO CONTEXT MAP"):
        lines_after = text.splitlines()
        idx = 1
        while idx < len(lines_after):
            ln = lines_after[idx].strip()
            if (
                not ln
                or ln.startswith(("PROJECT CODE MAP:", "├──", "└──", "│", "..."))
                or ln.endswith("/")
            ):
                idx += 1
                continue
            break
        text = "\n".join(lines_after[idx:])
    return text.strip()


def state_to_session(
    rec: SessionRecord,
    state: "AgentState",
    router: "ModelRouter",
    cfg: "VazirConfig",
) -> SessionRecord:
    serialized: List[Dict[str, Any]] = []
    for m in state.messages:
        item: Dict[str, Any] = {"role": m.role, "content": m.content}
        if m.tool_call_id:
            item["tool_call_id"] = m.tool_call_id
        if m.name:
            item["name"] = m.name
        if m.tool_calls:
            item["tool_calls"] = [
                {
                    "id": tc.id,
                    "name": tc.name,
                    "arguments": tc.arguments,
                    "thought_signature": tc.thought_signature,
                }
                for tc in m.tool_calls
            ]
        if m.images:
            item["images"] = [
                {"mime_type": str(im.get("mime_type", "image/png")), "data": str(im.get("data", ""))}
                for im in m.images[:4]
                if isinstance(im, dict) and im.get("data")
            ]
        serialized.append(item)

    first_user = next((m.content for m in state.messages if m.role == "user" and m.content.strip()), "")
    if first_user:
        title_src = extract_user_prompt_text(first_user)
        first_line = next((ln.strip() for ln in title_src.splitlines() if ln.strip()), "")
        clean = first_line or title_src
        rec.title = (clean[:32] + "...") if len(clean) > 32 else clean
    rec.messages = serialized
    rec.modified_files = list(state.modified_files)
    rec.undo_stack = list(state.undo_stack)
    rec.undo_files = dict(state.undo_files)
    rec.total_cost_usd = state.total_cost_usd
    rec.total_input_tokens = state.total_input_tokens
    rec.total_output_tokens = state.total_output_tokens
    rec.total_cached_tokens = state.total_cached_tokens
    rec.total_thinking_tokens = state.total_thinking_tokens
    rec.cost_by_model = dict(state.cost_by_model)
    rec.total_steps = state.total_steps or len(state.steps)
    rec.selection_mode = router.selection_mode
    rec.active_model = router.active_model
    rec.prompt_mode = state.prompt_mode or cfg.prompts.active_prompt
    rec.thinking_level = state.thinking_level or router.thinking_level
    rec.plan_mode = state.plan_mode
    rec.plan_items = list(state.plan_items)
    return rec


def session_to_state(rec: SessionRecord, system_prompt: str) -> "AgentState":
    from vazir.agent.loop import AgentState
    from vazir.agent.router import LLMMessage, ToolCall

    messages: List[LLMMessage] = []
    for raw in rec.messages:
        tcalls = [
            ToolCall(
                id=str(tc.get("id", "")),
                name=str(tc.get("name", "")),
                arguments=dict(tc.get("arguments") or {}),
                thought_signature=tc.get("thought_signature"),
            )
            for tc in (raw.get("tool_calls") or [])
        ]
        imgs = [
            {"mime_type": str(im.get("mime_type", "image/png")), "data": str(im.get("data", ""))}
            for im in (raw.get("images") or [])[:4]
            if isinstance(im, dict) and im.get("data")
        ]
        messages.append(LLMMessage(
            role=str(raw.get("role", "user")),
            content=str(raw.get("content", "")),
            tool_calls=tcalls,
            tool_call_id=raw.get("tool_call_id"),
            name=raw.get("name"),
            images=imgs,
        ))
    if not messages or messages[0].role != "system":
        messages.insert(0, LLMMessage(role="system", content=system_prompt))
    return AgentState(
        messages=messages,
        modified_files=list(rec.modified_files),
        undo_stack=list(rec.undo_stack),
        undo_files=dict(rec.undo_files),
        prompt_mode=rec.prompt_mode or "default",
        thinking_level=rec.thinking_level or "auto",
        plan_mode=bool(rec.plan_mode),
        plan_items=list(rec.plan_items),
        total_cost_usd=rec.total_cost_usd,
        total_input_tokens=rec.total_input_tokens,
        total_output_tokens=rec.total_output_tokens,
        total_cached_tokens=rec.total_cached_tokens,
        total_thinking_tokens=rec.total_thinking_tokens,
        cost_by_model=dict(rec.cost_by_model),
        total_steps=rec.total_steps,
    )


def session_to_markdown(rec: SessionRecord) -> str:
    """Форматирует сохранённую сессию в читаемый Markdown-отчёт."""
    lines = [f"# Сессия: {rec.title or rec.id}", ""]
    if rec.created_at or rec.updated_at:
        lines.append(f"- ID: `{rec.id}` | Обновлена: `{rec.updated_at or rec.created_at}`")
    if rec.workspace_path:
        lines.append(f"- Воркспейс: `{rec.workspace_path}`")
    lines.append(
        f"- Модель: `{rec.active_model or rec.selection_mode}` | Шаги: {rec.total_steps} | "
        f"Токены: ↑{rec.total_input_tokens} ↓{rec.total_output_tokens} | Стоимость: `${rec.total_cost_usd:.4f}`"
    )
    lines.append("")
    for m in rec.messages:
        role = m.get("role", "")
        content = str(m.get("content", "") or "")
        if role == "user":
            txt = extract_user_prompt_text(content)
            if not txt or txt.startswith("Verification failed."):
                continue
            lines.extend(["## Вы", "", txt, ""])
        elif role == "assistant":
            if content.strip():
                lines.extend(["## vazir", "", content.strip(), ""])
            elif m.get("tool_calls"):
                calls = ", ".join(str(tc.get("name", "")) for tc in (m.get("tool_calls") or []))
                lines.append(f"> Вызов инструментов: `{calls}`")
                lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _esc_html(raw: str) -> str:
    return (
        str(raw or "")
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _tc_diff_key(tc: Dict[str, Any]) -> str:
    args = json.dumps(tc.get("arguments") or {}, sort_keys=True, ensure_ascii=False, default=str)
    return f"diff:{tc.get('id', '')}:{hashlib.sha1(args.encode('utf-8', 'replace')).hexdigest()[:12]}"


def _render_diff_html(diff_text: str) -> str:
    rows: List[str] = []
    for ln in str(diff_text or "").splitlines():
        cls = "dl"
        if ln.startswith(("+++", "---", "diff ", "index ")):
            cls = "dl dm"
        elif ln.startswith("@@"):
            cls = "dl dh"
        elif ln.startswith("+"):
            cls = "dl da"
        elif ln.startswith("-"):
            cls = "dl dd"
        rows.append(f'<span class="{cls}">{_esc_html(ln)}</span>')
    return "\n".join(rows)


def session_to_html(
    rec: SessionRecord,
    *,
    ui_events: Optional[Dict[str, Dict[str, Any]]] = None,
    diffs: Optional[Dict[str, Any]] = None,
) -> str:
    """Генерирует автономный single-file HTML-отчёт в стиле Web UI vazir."""
    ev_map = ui_events or {}
    diff_map = diffs or {}
    blocks: List[str] = []
    msgs = rec.messages or []
    for i, m in enumerate(msgs):
        role = str(m.get("role", ""))
        content = str(m.get("content", "") or "")
        if role == "user":
            txt = extract_user_prompt_text(content)
            if not txt or txt.startswith("Verification failed."):
                continue
            blocks.append(
                f'<article class="msg user"><div class="mh">Вы</div>'
                f'<div class="mb pre">{_esc_html(txt)}</div></article>'
            )
        elif role == "assistant":
            tcalls = m.get("tool_calls") or []
            if tcalls:
                rows_html: List[str] = []
                for tc in tcalls:
                    tid = str(tc.get("id", ""))
                    tname = str(tc.get("name", ""))
                    targs = tc.get("arguments") or {}
                    dk = _tc_diff_key(tc)
                    ev = ev_map.get(dk) or {}
                    label = str(ev.get("label") or "")
                    if not label:
                        if tname == "run_subagent":
                            label = f"Субагент [{targs.get('role', 'explorer')}]: {str(targs.get('task', ''))[:80]}"
                        else:
                            arg_s = json.dumps(targs, ensure_ascii=False)
                            label = f"{tname}({arg_s[:90]})"
                    next_tool = next(
                        (x for x in msgs[i + 1:] if x.get("role") == "tool" and str(x.get("tool_call_id", "")) == tid),
                        None,
                    )
                    raw_out = str((next_tool or {}).get("content", "") or "")
                    sub_logs = "\n".join(str(s) for s in (ev.get("sub_logs") or []))
                    full_out = "\n\n".join(p for p in (sub_logs, raw_out[:3000]) if p)
                    ok = ev.get("result_ok")
                    if ok is None:
                        ok = not raw_out.startswith(("ERROR", "FAIL"))
                    st_cls = "ok" if ok else "fail"
                    st_mark = "✓" if ok else "✗"
                    out_html = f'<pre class="to">{_esc_html(full_out)}</pre>' if full_out else ""
                    rows_html.append(
                        f'<details class="tr {st_cls}"><summary>{st_mark} {_esc_html(label)}</summary>{out_html}</details>'
                    )
                    d_txt = str(diff_map.get(dk) or "")
                    if d_txt:
                        d_path = _esc_html(str(targs.get("path", "") or "diff"))
                        rows_html.append(
                            f'<details class="dc"><summary>diff · {d_path}</summary>'
                            f'<pre class="db">{_render_diff_html(d_txt)}</pre></details>'
                        )
                blocks.append(
                    f'<details class="tg" open><summary>Инструменты ({len(tcalls)})</summary>'
                    f'<div class="tl">{"".join(rows_html)}</div></details>'
                )
            if content.strip():
                blocks.append(
                    f'<article class="msg asst"><div class="mh">vazir</div>'
                    f'<div class="mb pre">{_esc_html(content.strip())}</div></article>'
                )
    body_html = "\n".join(blocks) or '<div class="empty">Сообщений в сессии нет.</div>'
    ws_line = f'<span>Воркспейс: <code>{_esc_html(rec.workspace_path)}</code></span>' if rec.workspace_path else ""
    model_lbl = _esc_html(rec.active_model or rec.selection_mode or "auto")
    date_lbl = _esc_html((rec.updated_at or rec.created_at or "").replace("T", " "))
    return (
        '<!doctype html><html lang="ru"><head><meta charset="utf-8"/>'
        '<meta name="viewport" content="width=device-width,initial-scale=1"/>'
        f'<title>vazir — {_esc_html(rec.title or rec.id)}</title>'
        '<style>'
        ':root{color-scheme:dark;--bg:#121314;--sf:#171819;--fd:#1b1c1e;--rs:#212325;--ln:rgba(255,255,255,.08);'
        '--tx:#ececed;--dm:#9b9ea3;--ac:#61d6d6;--acs:rgba(97,214,214,.1);--gr:#8fd19e;--grs:rgba(143,209,158,.12);'
        '--rd:#ee8b8b;--rds:rgba(238,139,139,.12);--mono:ui-monospace,Consolas,Menlo,monospace;--font:Inter,system-ui,sans-serif}'
        ':root[data-theme="light"]{color-scheme:light;--bg:#fcfcfc;--sf:#f5f5f6;--fd:#fff;--rs:#ededef;--ln:rgba(0,0,0,.09);'
        '--tx:#18191b;--dm:#585c62;--ac:#0b7c7c;--acs:rgba(11,124,124,.1);--gr:#16a34a;--grs:rgba(22,163,74,.1);'
        '--rd:#dc2626;--rds:rgba(220,38,38,.1)}'
        '*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--tx);font:14px/1.65 var(--font)}'
        '.hd{position:sticky;top:0;z-index:5;background:var(--sf);border-bottom:1px solid var(--ln);padding:12px 24px;'
        'display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap}'
        '.bt{font-weight:600;font-size:15px}.ac{color:var(--ac)}'
        '.ctrl{display:flex;gap:8px;align-items:center}'
        '.in,.btn{background:var(--fd);border:1px solid var(--ln);color:var(--tx);border-radius:8px;padding:5px 10px;font:12.5px var(--font)}'
        '.btn{cursor:pointer}.btn:hover{background:var(--rs)}'
        '.wrap{max-width:860px;margin:0 auto;padding:24px 20px 48px;display:flex;flex-direction:column;gap:16px}'
        '.meta{background:var(--sf);border:1px solid var(--ln);border-radius:12px;padding:14px 16px;display:flex;flex-wrap:wrap;gap:8px 18px;font-size:12.5px;color:var(--dm)}'
        '.meta code{color:var(--tx);font-family:var(--mono);font-size:12px}'
        '.msg{padding:14px 16px;border-radius:14px;border:1px solid var(--ln);background:var(--fd)}'
        '.msg.user{background:var(--rs);margin-left:auto;max-width:88%}'
        '.mh{font-size:11.5px;font-weight:600;color:var(--ac);margin-bottom:6px;text-transform:uppercase;letter-spacing:.04em}'
        '.msg.user .mh{color:var(--dm)}.pre{white-space:pre-wrap;overflow-wrap:anywhere}'
        '.tg{border:1px solid var(--ln);border-radius:12px;background:var(--sf);padding:8px 12px}'
        '.tg>summary,.tr>summary,.dc>summary{cursor:pointer;font:12.5px var(--mono);color:var(--dm)}'
        '.tl{display:flex;flex-direction:column;gap:6px;margin-top:8px}'
        '.tr{border-left:2px solid var(--ln);padding-left:10px}.tr.ok{border-color:var(--gr)}.tr.fail{border-color:var(--rd)}'
        '.to,.db{margin:6px 0 0;padding:10px;background:var(--bg);border:1px solid var(--ln);border-radius:8px;overflow:auto;max-height:320px;font:12px/1.5 var(--mono);white-space:pre}'
        '.dc{border:1px solid var(--ln);border-radius:10px;overflow:hidden;background:var(--sf);padding:6px 10px}'
        '.dl{display:block}.da{background:var(--grs);color:var(--gr)}.dd{background:var(--rds);color:var(--rd)}.dh{color:var(--ac)}.dm{color:var(--dm)}'
        '.dim{opacity:.25}.empty{color:var(--dm);text-align:center;padding:32px}'
        '</style></head><body>'
        f'<header class="hd"><div class="bt"><span class="ac">vazir</span> · {_esc_html(rec.title or rec.id)}</div>'
        '<div class="ctrl"><input id="q" class="in" type="search" placeholder="Поиск по отчёту..."/>'
        '<button class="btn" id="th">Тема</button></div></header>'
        '<main class="wrap">'
        f'<section class="meta"><span>ID: <code>{_esc_html(rec.id)}</code></span>'
        f'<span>Модель: <code>{model_lbl}</code></span><span>Шаги: <code>{rec.total_steps}</code></span>'
        f'<span>Токены: <code>↑{rec.total_input_tokens} ↓{rec.total_output_tokens}</code></span>'
        f'<span>Стоимость: <code>${rec.total_cost_usd:.4f}</code></span>'
        f'<span>Обновлена: <code>{date_lbl}</code></span>{ws_line}</section>'
        f'{body_html}</main>'
        '<script>'
        'document.getElementById("th").onclick=()=>{const r=document.documentElement;r.dataset.theme=r.dataset.theme==="light"?"dark":"light"};'
        'document.getElementById("q").oninput=(e)=>{const v=e.target.value.trim().toLowerCase();'
        'document.querySelectorAll(".msg,.tg").forEach(n=>{n.classList.toggle("dim",Boolean(v)&&!n.textContent.toLowerCase().includes(v))})};'
        '</script></body></html>'
    )


class SessionManager:
    """Хранит глобальные сессии в пользовательском каталоге ~/.config/vazir/sessions с привязкой workspace_path."""

    def __init__(self, project_root: Path, base_dir: Optional[Path] = None) -> None:
        self.project_root = project_root.resolve()
        self.root_dir = base_dir or (user_config_dir() / "sessions")
        self.dir = self.root_dir / "global"
        self.dir.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha1(str(self.project_root).encode("utf-8")).hexdigest()[:10]
        slug = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in self.project_root.name)
        self.legacy_dir = self.root_dir / f"{slug or 'proj'}_{digest}"

    def _clean_id(self, session_id: str) -> str:
        return "".join(ch for ch in session_id if ch.isalnum() or ch in ("-", "_")) or "session"

    def _path_for(self, session_id: str) -> Path:
        return self.dir / f"{self._clean_id(session_id)}.json"

    def _find_existing_path(self, session_id: str) -> Optional[Path]:
        primary = self._path_for(session_id)
        if primary.is_file():
            return primary
        fname = f"{self._clean_id(session_id)}.json"
        if self.legacy_dir.is_dir():
            cand = self.legacy_dir / fname
            if cand.is_file():
                return cand
        for p in self.root_dir.glob(f"*/{fname}"):
            if p.is_file():
                return p
        return None

    def _load_file(self, path: Path, fallback_id: str = "") -> Optional[SessionRecord]:
        if not path.is_file():
            return None
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(raw, dict):
            return None
        ws_path = str(raw.get("workspace_path") or "")
        ws_name = str(raw.get("workspace_name") or "")
        if not ws_name and ws_path:
            ws_name = Path(ws_path).name
        elif not ws_name and path.parent != self.dir and "_" in path.parent.name:
            ws_name = path.parent.name.rsplit("_", 1)[0]
        return SessionRecord(
            id=str(raw.get("id", fallback_id or path.stem)),
            title=str(raw.get("title", "Сессия")),
            created_at=str(raw.get("created_at", "")),
            updated_at=str(raw.get("updated_at", "")),
            workspace_path=ws_path,
            workspace_name=ws_name,
            messages=list(raw.get("messages") or []),
            modified_files=list(raw.get("modified_files") or []),
            undo_stack=list(raw.get("undo_stack") or []),
            undo_files=dict(raw.get("undo_files") or {}),
            total_cost_usd=float(raw.get("total_cost_usd", 0.0)),
            total_input_tokens=int(raw.get("total_input_tokens", 0)),
            total_output_tokens=int(raw.get("total_output_tokens", 0)),
            total_cached_tokens=int(raw.get("total_cached_tokens", 0)),
            total_thinking_tokens=int(raw.get("total_thinking_tokens", 0)),
            cost_by_model={str(k): float(v) for k, v in (raw.get("cost_by_model") or {}).items()},
            total_steps=int(raw.get("total_steps", 0)),
            selection_mode=str(raw.get("selection_mode", "auto")),
            active_model=raw.get("active_model"),
            prompt_mode=str(raw.get("prompt_mode", "default")),
            thinking_level=str(raw.get("thinking_level", "auto")),
            plan_mode=bool(raw.get("plan_mode", False)),
            plan_items=list(raw.get("plan_items") or []),
        )

    def create_session(
        self,
        title: str = "Новая сессия",
        *,
        selection_mode: str = "auto",
        active_model: Optional[str] = None,
        prompt_mode: str = "default",
    ) -> SessionRecord:
        now = datetime.now()
        sid = now.strftime("%Y%m%d_%H%M%S_%f")
        iso = now.isoformat(timespec="seconds")
        rec = SessionRecord(
            id=sid,
            title=title,
            created_at=iso,
            updated_at=iso,
            workspace_path=str(self.project_root),
            workspace_name=self.project_root.name,
            selection_mode=selection_mode,
            active_model=active_model,
            prompt_mode=prompt_mode,
        )
        self.save(rec)
        return rec

    def save(self, rec: SessionRecord) -> Path:
        rec.updated_at = datetime.now().isoformat(timespec="seconds")
        if not rec.workspace_path:
            rec.workspace_path = str(self.project_root)
        if not rec.workspace_name and rec.workspace_path:
            rec.workspace_name = Path(rec.workspace_path).name
        path = self._path_for(rec.id)
        payload = {
            "id": rec.id,
            "title": rec.title,
            "created_at": rec.created_at,
            "updated_at": rec.updated_at,
            "workspace_path": rec.workspace_path,
            "workspace_name": rec.workspace_name,
            "messages": rec.messages,
            "modified_files": rec.modified_files,
            "undo_stack": rec.undo_stack,
            "undo_files": rec.undo_files,
            "total_cost_usd": rec.total_cost_usd,
            "total_input_tokens": rec.total_input_tokens,
            "total_output_tokens": rec.total_output_tokens,
            "total_cached_tokens": rec.total_cached_tokens,
            "total_thinking_tokens": rec.total_thinking_tokens,
            "cost_by_model": rec.cost_by_model,
            "total_steps": rec.total_steps,
            "selection_mode": rec.selection_mode,
            "active_model": rec.active_model,
            "prompt_mode": rec.prompt_mode,
            "thinking_level": rec.thinking_level,
            "plan_mode": rec.plan_mode,
            "plan_items": rec.plan_items,
        }
        _atomic_write_text(path, json.dumps(payload, indent=2, ensure_ascii=False))
        return path

    def load(self, session_id: str) -> Optional[SessionRecord]:
        path = self._find_existing_path(session_id)
        if path is None:
            return None
        return self._load_file(path, fallback_id=session_id)

    def list_sessions(self, *, workspace_only: bool = False) -> List[SessionRecord]:
        seen: Dict[str, SessionRecord] = {}
        for p in self.dir.glob("*.json"):
            rec = self._load_file(p, fallback_id=p.stem)
            if rec is not None:
                seen[rec.id] = rec
        if self.root_dir.is_dir():
            for p in self.root_dir.glob("*/*.json"):
                if p.parent == self.dir:
                    continue
                rec = self._load_file(p, fallback_id=p.stem)
                if rec is not None and rec.id not in seen:
                    seen[rec.id] = rec
        items = list(seen.values())
        if workspace_only:
            cur_ws = str(self.project_root)
            items = [r for r in items if not r.workspace_path or r.workspace_path == cur_ws]
        items.sort(key=lambda r: r.updated_at or r.created_at or r.id, reverse=True)
        return items

    def search_sessions(
        self,
        query: str = "",
        *,
        workspace: str = "",
        limit: int = 60,
    ) -> List[Dict[str, Any]]:
        q_low = query.strip().lower()
        ws_filter = workspace.strip()
        hits: List[tuple[int, str, Dict[str, Any]]] = []
        for rec in self.list_sessions():
            if ws_filter and rec.workspace_path != ws_filter:
                continue
            snippet = ""
            matched_in = ""
            score = 0
            if not q_low:
                first_u = next(
                    (extract_user_prompt_text(str(m.get("content", ""))) for m in rec.messages if m.get("role") == "user"),
                    "",
                )
                snippet = first_u[:200]
            else:
                if q_low in (rec.title or "").lower() or q_low in rec.id.lower():
                    score += 3
                    matched_in = "заголовок"
                if q_low in (rec.workspace_path or "").lower() or q_low in (rec.workspace_name or "").lower():
                    score += 2
                    matched_in = matched_in or "воркспейс"
                for m in rec.messages:
                    role = str(m.get("role", ""))
                    raw_txt = str(m.get("content", "") or "")
                    txt = extract_user_prompt_text(raw_txt) if role == "user" else raw_txt
                    pos = txt.lower().find(q_low)
                    if pos >= 0:
                        score += 2 if role in ("user", "assistant") else 1
                        if not snippet:
                            start = max(0, pos - 70)
                            end = min(len(txt), pos + len(q_low) + 130)
                            prefix = "..." if start > 0 else ""
                            suffix = "..." if end < len(txt) else ""
                            snippet = prefix + " ".join(txt[start:end].split()) + suffix
                            matched_in = matched_in or role
                        break
                    for tc in (m.get("tool_calls") or []):
                        tc_txt = f"{tc.get('name', '')} {json.dumps(tc.get('arguments') or {}, ensure_ascii=False)}"
                        if q_low in tc_txt.lower():
                            score += 1
                            if not snippet:
                                snippet = tc_txt[:180]
                                matched_in = matched_in or "tool"
                            break
                if score == 0:
                    continue
                if not snippet:
                    first_u = next(
                        (extract_user_prompt_text(str(m.get("content", ""))) for m in rec.messages if m.get("role") == "user"),
                        "",
                    )
                    snippet = first_u[:180]
            hits.append((
                score,
                rec.updated_at or rec.created_at or rec.id,
                {
                    "id": rec.id,
                    "title": rec.title or "Новая сессия",
                    "created_at": rec.created_at,
                    "updated_at": rec.updated_at,
                    "workspace_path": rec.workspace_path,
                    "workspace_name": rec.workspace_name or (Path(rec.workspace_path).name if rec.workspace_path else ""),
                    "message_count": len(rec.messages),
                    "total_cost_usd": round(rec.total_cost_usd, 6),
                    "total_steps": rec.total_steps,
                    "active_model": rec.active_model,
                    "selection_mode": rec.selection_mode,
                    "snippet": snippet,
                    "matched_in": matched_in,
                },
            ))
        hits.sort(key=lambda item: (item[0], item[1]), reverse=True)
        return [item[2] for item in hits[:max(1, limit)]]

    def delete(self, session_id: str) -> bool:
        removed = False
        primary = self._path_for(session_id)
        if primary.is_file():
            primary.unlink()
            removed = True
        fname = f"{self._clean_id(session_id)}.json"
        if self.root_dir.is_dir():
            for p in self.root_dir.glob(f"*/{fname}"):
                if p.is_file():
                    p.unlink()
                    removed = True
        return removed
