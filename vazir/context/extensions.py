"""Совместимый загрузчик навыков (SKILL.md), команд (.md/.toml), расширений и хуков."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from vazir.core.config import (
    MAX_NOTES_BYTES,
    MAX_TEXT_BYTES,
    PROJECT_CONFIG_DIR_NAME,
    HookRule,
    MCPServerConfig,
    _load_toml,
    parse_hooks_dict,
    parse_mcp_servers_dict,
    user_config_dir,
)
from vazir.tools.runner import ExecutionRunner

_COMPAT_CLI_DIRS: Tuple[str, ...] = (".codex", ".gemini", ".claude", ".agents", ".cursor", ".opencode")


@dataclass
class AgentProfileSpec:
    name: str
    description: str
    prompt: str
    path: Path
    source: str = "user"
    tier: str = "auto"
    model: Optional[str] = None
    tools: List[str] = field(default_factory=list)
    max_steps: int = 10
    read_only: bool = True


@dataclass
class SkillSpec:
    name: str
    description: str
    path: Path
    base_dir: Path
    source: str = "user"
    allowed_tools: List[str] = field(default_factory=list)

    def resources(self) -> List[str]:
        items: List[str] = []
        for sub_name in ("scripts", "references", "assets"):
            sub = self.base_dir / sub_name
            if sub.is_dir():
                for p in sorted(sub.rglob("*")):
                    if p.is_file():
                        items.append(p.relative_to(self.base_dir).as_posix())
        return items[:40]

    def load_body(self) -> str:
        try:
            raw = self.path.read_text(encoding="utf-8-sig", errors="replace")
        except OSError as e:
            return f"Не удалось прочитать навык {self.name}: {e}"
        _, body = _split_frontmatter(raw)
        body = body.strip()
        if len(body) > MAX_TEXT_BYTES // 4:
            body = body[: MAX_TEXT_BYTES // 4] + "\n... (текст навыка сокращён)"
        res = self.resources()
        lines = [f"# SKILL: {self.name} ({self.base_dir.as_posix()})", body]
        if res:
            lines.append("\nРесурсы навыка (можно прочитать через read_file):")
            lines.extend(f"- {(self.base_dir / r).as_posix()}" for r in res)
        return "\n".join(lines)


@dataclass
class CustomCommand:
    name: str
    description: str
    prompt: str
    path: Path
    source: str = "user"

    def render(self, arguments: str = "") -> str:
        text = self.prompt.strip()
        arg = arguments.strip()
        if "$ARGUMENTS" in text:
            return text.replace("$ARGUMENTS", arg)
        if "{{args}}" in text:
            return text.replace("{{args}}", arg)
        if arg:
            return f"{text}\n\n{arg}"
        return text


@dataclass
class ExtensionSpec:
    name: str
    version: str
    description: str
    root: Path
    source: str = "user"
    enabled: bool = True
    trusted: bool = True
    mcp_servers: Dict[str, MCPServerConfig] = field(default_factory=dict)
    hooks: List[HookRule] = field(default_factory=list)
    context_files: List[Path] = field(default_factory=list)
    skills_dirs: List[Path] = field(default_factory=list)
    commands_dirs: List[Path] = field(default_factory=list)
    agents_dirs: List[Path] = field(default_factory=list)


@dataclass
class ExtensionRegistry:
    skills: Dict[str, SkillSpec] = field(default_factory=dict)
    commands: Dict[str, CustomCommand] = field(default_factory=dict)
    agents: Dict[str, AgentProfileSpec] = field(default_factory=dict)
    extensions: List[ExtensionSpec] = field(default_factory=list)
    mcp_servers: Dict[str, MCPServerConfig] = field(default_factory=dict)
    hooks: List[HookRule] = field(default_factory=list)
    context_texts: List[Tuple[str, str]] = field(default_factory=list)


def _split_frontmatter(text: str) -> Tuple[Dict[str, Any], str]:
    norm = text.lstrip("\ufeff").replace("\r\n", "\n")
    if not norm.startswith("---\n"):
        return {}, norm
    end = norm.find("\n---", 4)
    if end == -1:
        return {}, norm
    fm_raw = norm[4:end]
    body = norm[end + 4 :]
    if body.startswith("\n"):
        body = body[1:]
    meta: Dict[str, Any] = {}
    cur_list_key: Optional[str] = None
    for raw_ln in fm_raw.splitlines():
        ln = raw_ln.rstrip()
        if not ln.strip() or ln.lstrip().startswith("#"):
            continue
        if cur_list_key and ln.lstrip().startswith("- "):
            meta.setdefault(cur_list_key, []).append(ln.lstrip()[2:].strip().strip("\"'"))
            continue
        cur_list_key = None
        if ":" not in ln:
            continue
        k, _, v = ln.partition(":")
        key = k.strip().lower()
        val = v.strip()
        if not val:
            meta[key] = []
            cur_list_key = key
        elif val.startswith("[") and val.endswith("]"):
            inner = val[1:-1].strip()
            meta[key] = [x.strip().strip("\"'") for x in inner.split(",") if x.strip()] if inner else []
        else:
            meta[key] = val.strip("\"'")
    return meta, body


def _scan_skills_dir(directory: Path, *, source: str) -> List[SkillSpec]:
    if not directory.is_dir():
        return []
    found: List[SkillSpec] = []
    for entry in sorted(directory.iterdir()):
        if not entry.is_dir():
            continue
        skill_md = entry / "SKILL.md"
        if not skill_md.is_file():
            continue
        try:
            raw = skill_md.read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            continue
        meta, _ = _split_frontmatter(raw)
        name = str(meta.get("name") or entry.name).strip()
        desc = str(meta.get("description") or "").strip()
        if not desc:
            # Fallback: первая содержательная строка после заголовка
            _, body = _split_frontmatter(raw)
            desc = next(
                (ln.strip("# ").strip() for ln in body.splitlines() if ln.strip() and not ln.strip().startswith("#")),
                f"Навык {name}",
            )[:160]
        raw_allowed = meta.get("allowed-tools") or meta.get("allowed_tools") or []
        if isinstance(raw_allowed, str):
            allowed = [x.strip() for x in raw_allowed.split(",") if x.strip()]
        elif isinstance(raw_allowed, list):
            allowed = [str(x).strip() for x in raw_allowed if str(x).strip()]
        else:
            allowed = []
        found.append(SkillSpec(
            name=name,
            description=desc,
            path=skill_md,
            base_dir=entry,
            source=source,
            allowed_tools=allowed,
        ))
    return found


def _scan_commands_dir(directory: Path, *, source: str) -> List[CustomCommand]:
    if not directory.is_dir():
        return []
    found: List[CustomCommand] = []
    for p in sorted(directory.rglob("*")):
        if not p.is_file() or p.suffix.lower() not in (".md", ".toml"):
            continue
        rel_parts = p.relative_to(directory).with_suffix("").parts
        cmd_name = ":".join(rel_parts)
        try:
            if p.suffix.lower() == ".toml":
                data = _load_toml(p)
                prompt = str(data.get("prompt") or "").strip()
                desc = str(data.get("description") or f"Команда /{cmd_name}").strip()
            else:
                raw = p.read_text(encoding="utf-8-sig", errors="replace")
                meta, body = _split_frontmatter(raw)
                prompt = body.strip()
                desc = str(meta.get("description") or "").strip() or (
                    next((ln.strip("# ").strip() for ln in prompt.splitlines() if ln.strip()), f"Команда /{cmd_name}")[:120]
                )
        except (OSError, ValueError):
            continue
        if not prompt:
            continue
        found.append(CustomCommand(
            name=cmd_name,
            description=desc,
            prompt=prompt,
            path=p,
            source=source,
        ))
    return found


def _scan_agents_dir(directory: Path, *, source: str) -> List[AgentProfileSpec]:
    if not directory.is_dir():
        return []
    found: List[AgentProfileSpec] = []
    for p in sorted(directory.glob("*.md")):
        if not p.is_file():
            continue
        try:
            raw = p.read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            continue
        meta, body = _split_frontmatter(raw)
        prompt = body.strip()
        if not prompt:
            continue
        name = str(meta.get("name") or p.stem).strip()
        desc = str(meta.get("description") or "").strip() or (
            next((ln.strip("# ").strip() for ln in prompt.splitlines() if ln.strip()), f"Агент {name}")[:140]
        )
        raw_tools = meta.get("tools") or meta.get("allowed-tools") or meta.get("allowed_tools") or []
        if isinstance(raw_tools, str):
            tools = [x.strip() for x in raw_tools.split(",") if x.strip()]
        elif isinstance(raw_tools, list):
            tools = [str(x).strip() for x in raw_tools if str(x).strip()]
        else:
            tools = []
        tier_raw = str(meta.get("tier") or meta.get("model_tier") or "auto").strip().lower()
        tier = tier_raw if tier_raw in ("auto", "fast", "primary") else "auto"
        model_val = str(meta.get("model") or "").strip() or None
        if model_val in ("fast", "primary"):
            tier = model_val
            model_val = None
        try:
            max_steps = max(1, min(30, int(meta.get("max_steps") or 10)))
        except (TypeError, ValueError):
            max_steps = 10
        ro_raw = str(meta.get("read_only", "")).strip().lower()
        if ro_raw in ("false", "0", "no"):
            read_only = False
        elif ro_raw in ("true", "1", "yes"):
            read_only = True
        else:
            write_markers = {"write_file", "apply_patch", "replace_symbol", "move_file", "delete_file", "run_command"}
            read_only = not bool(set(tools) & write_markers)
        found.append(AgentProfileSpec(
            name=name,
            description=desc,
            prompt=prompt,
            path=p,
            source=source,
            tier=tier,
            model=model_val,
            tools=tools,
            max_steps=max_steps,
            read_only=read_only,
        ))
    return found


def _parse_extension_dir(ext_dir: Path, *, source: str, trusted: bool) -> Optional[ExtensionSpec]:
    if not ext_dir.is_dir():
        return None
    manifest: Dict[str, Any] = {}
    for rel in (
        "vazir-extension.json",
        "gemini-extension.json",
        ".claude-plugin/plugin.json",
        ".cursor-plugin/plugin.json",
    ):
        cand = ext_dir / rel
        if cand.is_file():
            try:
                raw = json.loads(cand.read_text(encoding="utf-8-sig"))
                if isinstance(raw, dict):
                    manifest = raw
                    break
            except (OSError, ValueError):
                pass

    name = str(manifest.get("name") or ext_dir.name).strip()
    version = str(manifest.get("version") or "0.1.0").strip()
    description = str(manifest.get("description") or "").strip()
    enabled = bool(manifest.get("enabled", True)) and not (ext_dir / ".disabled").exists()

    mcp_servers: Dict[str, MCPServerConfig] = {}
    if isinstance(manifest.get("mcpServers"), dict):
        mcp_servers.update(parse_mcp_servers_dict(manifest["mcpServers"], source=f"ext:{name}", trusted=trusted))
    mcp_file = ext_dir / ".mcp.json"
    if mcp_file.is_file():
        try:
            raw_mcp = json.loads(mcp_file.read_text(encoding="utf-8-sig"))
            if isinstance(raw_mcp, dict):
                srv_map = raw_mcp.get("mcpServers") if isinstance(raw_mcp.get("mcpServers"), dict) else raw_mcp
                mcp_servers.update(parse_mcp_servers_dict(srv_map, source=f"ext:{name}", trusted=trusted))
        except (OSError, ValueError):
            pass

    hooks: List[HookRule] = []
    if isinstance(manifest.get("hooks"), dict):
        hooks.extend(parse_hooks_dict(manifest["hooks"], source=f"ext:{name}", trusted=trusted))
    for hooks_rel in ("hooks/hooks.json", "hooks.json"):
        hf = ext_dir / hooks_rel
        if hf.is_file():
            try:
                raw_h = json.loads(hf.read_text(encoding="utf-8-sig"))
                if isinstance(raw_h, dict):
                    h_map = raw_h.get("hooks") if isinstance(raw_h.get("hooks"), dict) else raw_h
                    hooks.extend(parse_hooks_dict(h_map, source=f"ext:{name}", trusted=trusted))
            except (OSError, ValueError):
                pass

    context_files: List[Path] = []
    ctx_decl = manifest.get("contextFileName")
    ctx_candidates = [str(ctx_decl)] if isinstance(ctx_decl, str) and ctx_decl else ["VAZIR.md", "GEMINI.md", "CLAUDE.md", "AGENTS.md"]
    for c_name in ctx_candidates:
        cp = ext_dir / c_name
        if cp.is_file():
            context_files.append(cp)
            break

    skills_dirs = [ext_dir / "skills"] if (ext_dir / "skills").is_dir() else []
    commands_dirs = [ext_dir / "commands"] if (ext_dir / "commands").is_dir() else []
    agents_dirs = [ext_dir / "agents"] if (ext_dir / "agents").is_dir() else []

    if not (manifest or mcp_servers or hooks or context_files or skills_dirs or commands_dirs or agents_dirs):
        return None
    return ExtensionSpec(
        name=name,
        version=version,
        description=description,
        root=ext_dir,
        source=source,
        enabled=enabled,
        trusted=trusted,
        mcp_servers=mcp_servers,
        hooks=hooks,
        context_files=context_files,
        skills_dirs=skills_dirs,
        commands_dirs=commands_dirs,
        agents_dirs=agents_dirs,
    )


def load_extensions_registry(
    root: Path,
    *,
    include_user: bool = True,
    trust_project_extensions: bool = False,
) -> ExtensionRegistry:
    """Собирает навыки, команды, расширения, MCP и хуки с приоритетом проект > пользователь."""
    reg = ExtensionRegistry()
    home = Path.home()
    u_cfg = user_config_dir()

    skill_roots: List[Tuple[Path, str]] = []
    cmd_roots: List[Tuple[Path, str]] = []
    agent_roots: List[Tuple[Path, str]] = []

    if include_user:
        for cli_dir in _COMPAT_CLI_DIRS:
            skill_roots.append((home / cli_dir / "skills", f"user:{cli_dir}"))
        skill_roots.append((u_cfg / "skills", "user:vazir"))

        for cli_dir in (".gemini", ".claude"):
            cmd_roots.append((home / cli_dir / "commands", f"user:{cli_dir}"))
        cmd_roots.append((u_cfg / "commands", "user:vazir"))

        for cli_dir in (".claude", ".codex", ".agents"):
            agent_roots.append((home / cli_dir / "agents", f"user:{cli_dir}"))
        agent_roots.append((u_cfg / "agents", "user:vazir"))

        user_ext_root = u_cfg / "extensions"
        if user_ext_root.is_dir():
            for ext_dir in sorted(user_ext_root.iterdir()):
                ext = _parse_extension_dir(ext_dir, source="user", trusted=True)
                if ext is not None:
                    reg.extensions.append(ext)

    proj_ext_root = root / PROJECT_CONFIG_DIR_NAME / "extensions"
    if proj_ext_root.is_dir():
        for ext_dir in sorted(proj_ext_root.iterdir()):
            ext = _parse_extension_dir(ext_dir, source="project", trusted=trust_project_extensions)
            if ext is not None:
                reg.extensions.append(ext)

    for ext in reg.extensions:
        if not ext.enabled:
            continue
        for sd in ext.skills_dirs:
            skill_roots.append((sd, f"ext:{ext.name}"))
        for cd in ext.commands_dirs:
            cmd_roots.append((cd, f"ext:{ext.name}"))
        for ad in ext.agents_dirs:
            agent_roots.append((ad, f"ext:{ext.name}"))
        reg.mcp_servers.update(ext.mcp_servers)
        reg.hooks.extend(ext.hooks)
        for cf in ext.context_files:
            try:
                txt = cf.read_text(encoding="utf-8-sig", errors="replace").strip()
            except OSError:
                continue
            if txt:
                if len(txt.encode("utf-8")) > MAX_NOTES_BYTES:
                    txt = txt[: MAX_NOTES_BYTES // 2] + "\n… (контекст расширения сокращён)"
                reg.context_texts.append((f"{ext.name}/{cf.name}", txt))

    for cli_dir in _COMPAT_CLI_DIRS:
        skill_roots.append((root / cli_dir / "skills", f"project:{cli_dir}"))
    skill_roots.append((root / PROJECT_CONFIG_DIR_NAME / "skills", "project:vazir"))

    for cli_dir in (".gemini", ".claude"):
        cmd_roots.append((root / cli_dir / "commands", f"project:{cli_dir}"))
    cmd_roots.append((root / PROJECT_CONFIG_DIR_NAME / "commands", "project:vazir"))

    for cli_dir in (".claude", ".codex", ".agents"):
        agent_roots.append((root / cli_dir / "agents", f"project:{cli_dir}"))
    agent_roots.append((root / PROJECT_CONFIG_DIR_NAME / "agents", "project:vazir"))

    for sd, src in skill_roots:
        for sk in _scan_skills_dir(sd, source=src):
            reg.skills[sk.name] = sk

    for cd, src in cmd_roots:
        for cmd in _scan_commands_dir(cd, source=src):
            reg.commands[cmd.name] = cmd

    for ad, src in agent_roots:
        for ag in _scan_agents_dir(ad, source=src):
            reg.agents[ag.name] = ag

    return reg


def skills_index_block(registry: ExtensionRegistry) -> str:
    if not registry.skills:
        return ""
    lines = [
        "AVAILABLE SKILLS (call load_skill(name) when a task matches a skill description):"
    ]
    for name in sorted(registry.skills):
        sk = registry.skills[name]
        lines.append(f"- {sk.name}: {sk.description}")
    return "\n".join(lines)


def extension_context_block(registry: ExtensionRegistry) -> str:
    if not registry.context_texts:
        return ""
    sep = "-" * 60
    parts = [
        f"EXTENSION CONTEXT ({label}):\n{sep}\n{txt}\n{sep}"
        for label, txt in registry.context_texts
    ]
    return "\n\n".join(parts)


def install_extension(source: str, target_base: Optional[Path] = None) -> Tuple[bool, str]:
    """Устанавливает расширение из локальной папки или git-репозитория в ~/.config/vazir/extensions."""
    src_clean = source.strip().strip("\"'")
    if not src_clean:
        return False, "Укажите локальный путь или git URL расширения."
    base = target_base or (user_config_dir() / "extensions")
    base.mkdir(parents=True, exist_ok=True)

    local_src = Path(src_clean).expanduser()
    if local_src.is_dir():
        name = local_src.resolve().name
        dest = base / name
        if dest.exists():
            return False, f"Расширение '{name}' уже установлено: {dest}"
        shutil.copytree(local_src.resolve(), dest)
        return True, f"Расширение '{name}' установлено в {dest}"

    if src_clean.startswith(("https://", "http://", "ssh://", "git@")):
        slug = src_clean.rstrip("/").rsplit("/", 1)[-1]
        if slug.endswith(".git"):
            slug = slug[:-4]
        name = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in slug) or "extension"
        dest = base / name
        if dest.exists():
            return False, f"Расширение '{name}' уже установлено: {dest}"
        try:
            res = subprocess.run(
                ["git", "clone", "--depth", "1", src_clean, str(dest)],
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
            )
        except (OSError, subprocess.SubprocessError) as e:
            return False, f"Не удалось клонировать {src_clean}: {e}"
        if res.returncode != 0:
            shutil.rmtree(dest, ignore_errors=True)
            return False, f"Ошибка git clone: {(res.stderr or res.stdout).strip()}"
        return True, f"Расширение '{name}' установлено в {dest}"

    return False, f"Источник не найден или не поддерживается: {source}"


def remove_extension(name: str, target_base: Optional[Path] = None) -> Tuple[bool, str]:
    clean = name.strip()
    if not clean:
        return False, "Укажите имя расширения."
    base = target_base or (user_config_dir() / "extensions")
    dest = (base / clean).resolve()
    if not dest.is_relative_to(base.resolve()) or not dest.is_dir():
        return False, f"Расширение '{clean}' не найдено."
    shutil.rmtree(dest)
    return True, f"Расширение '{clean}' удалено."


def _discover_skills_in_source(src_dir: Path) -> List[SkillSpec]:
    """Ищет SKILL.md в корне, skills/*, .{agents,claude,vazir,codex,gemini,cursor}/skills/* и вложенно."""
    found: List[SkillSpec] = []
    seen_dirs: Set[Path] = set()

    def _add_skill_dir(d: Path) -> None:
        resolved = d.resolve()
        if resolved in seen_dirs or not (resolved / "SKILL.md").is_file():
            return
        try:
            raw = (resolved / "SKILL.md").read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            return
        meta, body = _split_frontmatter(raw)
        name = str(meta.get("name") or resolved.name).strip()
        desc = str(meta.get("description") or "").strip() or (
            next((ln.strip("# ").strip() for ln in body.splitlines() if ln.strip()), f"Навык {name}")[:160]
        )
        seen_dirs.add(resolved)
        found.append(SkillSpec(name=name, description=desc, path=resolved / "SKILL.md", base_dir=resolved, source="remote"))

    if (src_dir / "SKILL.md").is_file():
        _add_skill_dir(src_dir)
    for rel in ("skills", ".agents/skills", ".claude/skills", ".vazir/skills", ".codex/skills", ".gemini/skills", ".cursor/skills"):
        cand = src_dir / rel
        if cand.is_dir():
            for sk in _scan_skills_dir(cand, source="remote"):
                if sk.base_dir.resolve() not in seen_dirs:
                    seen_dirs.add(sk.base_dir.resolve())
                    found.append(sk)
    if not found:
        for p in sorted(src_dir.rglob("SKILL.md")):
            rel_parts = p.relative_to(src_dir).parts
            if any(part in (".git", "node_modules", "__pycache__") for part in rel_parts) or len(rel_parts) > 5:
                continue
            _add_skill_dir(p.parent)
    return found


def _parse_skill_source(source: str) -> Tuple[str, Optional[str], str]:
    """Разбирает локальный путь, owner/repo или GitHub URL (включая /tree/<branch>/<subpath>)."""
    raw = source.strip().strip("\"'")
    m_tree = re.match(
        r'^(https://github\.com/[^/]+/[^/]+?)(?:\.git)?/tree/([^/]+)(?:/(.*))?$',
        raw.rstrip("/"),
    )
    if m_tree:
        repo_url = m_tree.group(1) + ".git"
        return repo_url, m_tree.group(2), (m_tree.group(3) or "").strip("/")
    if raw.startswith(("https://", "http://", "ssh://", "git@")):
        clean_url = raw.rstrip("/")
        if clean_url.startswith("https://github.com/") and not clean_url.endswith(".git"):
            clean_url += ".git"
        return clean_url, None, ""
    if re.match(r'^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$', raw) and not Path(raw).expanduser().exists():
        return f"https://github.com/{raw}.git", None, ""
    return raw, None, ""


def install_skill(
    source: str,
    *,
    skill_names: Optional[List[str]] = None,
    target_base: Optional[Path] = None,
    list_only: bool = False,
    overwrite: bool = True,
) -> Tuple[bool, str]:
    """Устанавливает один или несколько SKILL.md из GitHub/git-репозитория или локальной папки."""
    import tempfile

    parsed_src, branch, subpath = _parse_skill_source(source)
    if not parsed_src:
        return False, "Укажите путь, owner/repo или URL репозитория со скиллами."

    dest_base = target_base or (user_config_dir() / "skills")
    tmp_obj: Optional[tempfile.TemporaryDirectory[str]] = None
    try:
        local_p = Path(parsed_src).expanduser()
        if local_p.is_dir():
            scan_root = local_p.resolve()
        elif parsed_src.startswith(("https://", "http://", "ssh://", "git@")):
            tmp_obj = tempfile.TemporaryDirectory(prefix="vazir_skill_")
            clone_dir = Path(tmp_obj.name) / "repo"
            cmd = ["git", "clone", "--depth", "1"]
            if branch:
                cmd.extend(["--branch", branch])
            cmd.extend([parsed_src, str(clone_dir)])
            try:
                res = subprocess.run(cmd, capture_output=True, encoding="utf-8", errors="replace", timeout=60)
            except (OSError, subprocess.SubprocessError) as e:
                return False, f"Не удалось клонировать {parsed_src}: {e}"
            if res.returncode != 0:
                return False, f"Ошибка git clone: {(res.stderr or res.stdout).strip()}"
            scan_root = (clone_dir / subpath).resolve() if subpath else clone_dir.resolve()
            if not scan_root.is_dir():
                return False, f"Подкаталог '{subpath}' не найден в репозитории."
        else:
            return False, f"Источник не найден или не поддерживается: {source}"

        available = _discover_skills_in_source(scan_root)
        if not available:
            return False, f"В источнике '{source}' не найдено ни одного SKILL.md."

        if list_only:
            lines = [f"Доступные навыки в {source} ({len(available)}):"]
            for sk in available:
                lines.append(f"  - {sk.name}: {sk.description[:90]}")
            return True, "\n".join(lines)

        wanted_low = {s.strip().lower() for s in (skill_names or []) if s and s.strip()}
        if wanted_low:
            selected = [
                sk for sk in available
                if sk.name.lower() in wanted_low or sk.base_dir.name.lower() in wanted_low
            ]
            if not selected:
                avail_names = ", ".join(sk.name for sk in available[:25])
                return False, f"Навыки {', '.join(sorted(wanted_low))} не найдены. Доступные: {avail_names}"
        else:
            selected = available

        dest_base.mkdir(parents=True, exist_ok=True)
        installed: List[str] = []
        for sk in selected:
            slug = "".join(ch if ch.isalnum() or ch in ("-", "_", ".") else "-" for ch in sk.name).strip("-") or sk.base_dir.name
            dst = (dest_base / slug).resolve()
            if not dst.is_relative_to(dest_base.resolve()):
                continue
            if dst.exists():
                if not overwrite:
                    continue
                shutil.rmtree(dst)
            shutil.copytree(sk.base_dir, dst, ignore=shutil.ignore_patterns(".git", "__pycache__"))
            installed.append(f"{sk.name} -> {dst}")

        if not installed:
            return False, "Ни один навык не был установлен."
        return True, f"Установлено навыков ({len(installed)}):\n" + "\n".join(f"  ✓ {x}" for x in installed)
    finally:
        if tmp_obj is not None:
            tmp_obj.cleanup()


def remove_skill(name: str, target_base: Optional[Path] = None) -> Tuple[bool, str]:
    clean = name.strip()
    if not clean:
        return False, "Укажите имя навыка."
    base = target_base or (user_config_dir() / "skills")
    if not base.is_dir():
        return False, f"Навык '{clean}' не найден."
    cand = (base / clean).resolve()
    if cand.is_relative_to(base.resolve()) and cand.is_dir():
        shutil.rmtree(cand)
        return True, f"Навык '{clean}' удалён."
    for sk in _scan_skills_dir(base, source="user"):
        if sk.name.lower() == clean.lower():
            shutil.rmtree(sk.base_dir)
            return True, f"Навык '{sk.name}' удалён."
    return False, f"Навык '{clean}' не найден в {base}."


def run_hooks(
    hooks: List[HookRule],
    event_name: str,
    tool_name: str,
    tool_input: Dict[str, Any],
    root: Path,
    *,
    auto_confirm: bool = False,
    confirm_fn: Optional[Callable[[str], bool]] = None,
    trusted_hashes: Optional[Set[str]] = None,
) -> Tuple[bool, str]:
    """Исполняет совместимые хуки (PreToolUse/PostToolUse/Stop) со stdin JSON и проверкой доверия."""
    matched: List[HookRule] = []
    for h in hooks:
        if h.event != event_name:
            continue
        pat = h.matcher.strip()
        if not pat or pat == "*":
            matched.append(h)
            continue
        try:
            if re.search(pat, tool_name):
                matched.append(h)
        except re.error:
            if pat == tool_name:
                matched.append(h)

    if not matched:
        return True, ""

    notes: List[str] = []
    payload_json = json.dumps(
        {
            "event": event_name,
            "hook_event_name": event_name,
            "tool_name": tool_name,
            "tool_input": tool_input,
            "cwd": str(root),
        },
        ensure_ascii=False,
    )

    for h in matched:
        cmd = h.command.replace("{file}", str(tool_input.get("path", "")))
        digest = hashlib.sha256(f"{h.event}:{cmd}".encode("utf-8")).hexdigest()
        is_trusted = h.trusted or auto_confirm or (trusted_hashes is not None and digest in trusted_hashes)
        if not is_trusted:
            if confirm_fn is None or not confirm_fn(f"[Hook {h.event} · {h.source}] {cmd}"):
                continue
            if trusted_hashes is not None:
                trusted_hashes.add(digest)

        popen_target, use_shell = ExecutionRunner._prepare_exec(cmd, trusted=False)
        try:
            res = subprocess.run(
                popen_target,
                cwd=root,
                shell=use_shell,
                input=payload_json,
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=h.timeout,
            )
        except (OSError, subprocess.SubprocessError) as e:
            notes.append(f"[Hook {h.event} error]: {e}")
            continue

        stdout = (res.stdout or "").strip()
        stderr = (res.stderr or "").strip()
        if res.returncode == 2:
            return False, stderr or stdout or f"Заблокировано хуком {h.event}: {cmd}"

        if stdout.startswith("{"):
            try:
                data = json.loads(stdout)
                if isinstance(data, dict):
                    decision = str(data.get("decision") or "").lower()
                    if decision in ("deny", "block"):
                        reason = str(data.get("reason") or stderr or f"Заблокировано хуком {h.event}")
                        return False, reason
                    extra = data.get("additionalContext") or data.get("systemMessage")
                    if extra:
                        notes.append(str(extra))
            except ValueError:
                pass
        elif stdout and event_name == "PostToolUse":
            notes.append(stdout[:600])

    return True, "\n".join(notes)
