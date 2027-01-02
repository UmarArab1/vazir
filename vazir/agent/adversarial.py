"""Оркестратор состязательного протокола верификации «Red Team / Blue Team»."""

from __future__ import annotations

import json
import re
import shlex
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, List, Optional, Tuple

from vazir.agent.subagents import run_subagent_task
from vazir.context.mapper import GitDetector
from vazir.context.skeleton import UniversalSkeletonExtractor
from vazir.core.config import VazirConfig
from vazir.core.security import resolve_inside
from vazir.tools.fs import read_source
from vazir.tools.runner import ExecutionRunner

if TYPE_CHECKING:
    from vazir.agent.loop import AgentLoop, AgentState


@dataclass
class AdversarialResult:
    """Итоговый результат состязательной дуэли Red Team / Blue Team."""

    ok: bool
    status: str  # "hardened" | "breached" | "skipped" | "error"
    rounds: int
    vulnerabilities_found: List[str]
    adversarial_tests_path: Optional[str]
    summary: str
    total_cost_usd: float = 0.0


def _emit_adversarial(
    loop: "AgentLoop",
    *,
    round_num: int = 1,
    phase: str = "",
    role: str = "",
    status: str = "",
    message: str = "",
    vectors: Optional[List[str]] = None,
    vulns_blocked: int = 0,
    test_path: Optional[str] = None,
) -> None:
    payload: dict[str, object] = {"kind": "adversarial", "round": round_num}
    if phase:
        payload["phase"] = phase
    if role:
        payload["role"] = role
    if status:
        payload["status"] = status
    if message:
        payload["message"] = message
    if vectors:
        payload["vectors"] = list(vectors)
    if vulns_blocked or status:
        payload["vulns_blocked"] = vulns_blocked
    if test_path:
        payload["adversarial_tests_path"] = test_path
    loop._emit("adversarial", json.dumps(payload, ensure_ascii=False))


def detect_test_framework(root: Path, cfg: VazirConfig) -> Tuple[str, str]:
    """Определяет тестовый фреймворк и базовую команду запуска для проекта."""
    for cmd in cfg.project.verification_commands:
        low = cmd.strip().lower()
        if low.startswith("pytest") or " -m pytest" in low:
            return "pytest", cmd.strip()
        if " -m unittest" in low:
            return "unittest", cmd.strip()
        if low.startswith("npm test"):
            return "npm", "npm test"
        if low.startswith("cargo test"):
            return "cargo", "cargo test"
        if low.startswith("go test"):
            return "go", cmd.strip()
        if low.startswith("flutter test"):
            return "flutter", "flutter test"

    if (root / "pyproject.toml").is_file() or (root / "pytest.ini").is_file() or (root / "tests").is_dir():
        return "pytest", "pytest -v"
    if (root / "package.json").is_file():
        return "npm", "npm test"
    if (root / "Cargo.toml").is_file():
        return "cargo", "cargo test"
    if (root / "go.mod").is_file():
        return "go", "go test ./..."
    return "pytest", "pytest -v"


def _pick_target_stem(target_files: List[str], adv_dir: str) -> str:
    adv_prefix = adv_dir.replace("\\", "/").strip("/") + "/"
    for raw in target_files:
        norm = raw.replace("\\", "/").lstrip("./")
        if not norm or norm.startswith(adv_prefix) or "test_redteam_" in norm:
            continue
        stem = re.sub(r"[^a-zA-Z0-9_]+", "_", Path(norm).stem).strip("_").lower()
        if stem:
            return stem[:40]
    return "module"


def _is_adv_test_path(rel: str, adv_dir: str) -> bool:
    norm = rel.replace("\\", "/").lstrip("./").lower()
    adv_prefix = adv_dir.replace("\\", "/").strip("/").lower() + "/"
    return norm.startswith(adv_prefix) or "test_redteam_" in norm


def _collect_diff_and_signatures(
    loop: "AgentLoop",
    target_files: List[str],
    adv_dir: str,
) -> Tuple[str, str]:
    ok_d, diff_out = GitDetector.get_diff(loop.root)
    if not ok_d or diff_out == "Изменений (diff) нет.":
        ok_s, staged_out = GitDetector.get_diff(loop.root, staged=True)
        if ok_s and staged_out != "Изменений (diff) нет.":
            diff_out = staged_out
        else:
            diff_out = ""

    sig_blocks: List[str] = []
    for rel in target_files[:8]:
        if _is_adv_test_path(rel, adv_dir):
            continue
        target = resolve_inside(loop.root, rel)
        if target is None or not target.is_file():
            continue
        try:
            raw = read_source(target)
        except (OSError, ValueError):
            continue
        skel = UniversalSkeletonExtractor.extract(raw, target)
        sig_blocks.append(f"### {rel}\n{skel[:2500]}")
    return (diff_out[:12000] if diff_out else "(git diff пуст — анализируйте целевые файлы)"), "\n\n".join(sig_blocks)


def _find_created_adv_test(
    loop: "AgentLoop",
    expected_rel: str,
    adv_dir: str,
    sub_modified: List[str],
) -> Optional[str]:
    for cand in [expected_rel, *sub_modified]:
        if not cand:
            continue
        norm = loop._norm_rel(cand).replace("\\", "/").lstrip("./")
        if _is_adv_test_path(norm, adv_dir):
            p = resolve_inside(loop.root, norm)
            if p is not None and p.is_file():
                return norm
    adv_path = resolve_inside(loop.root, adv_dir)
    if adv_path is not None and adv_path.is_dir():
        files = sorted(
            (f for f in adv_path.iterdir() if f.is_file() and f.name.startswith("test_redteam_")),
            key=lambda f: f.stat().st_mtime,
            reverse=True,
        )
        if files:
            return files[0].relative_to(loop.root).as_posix()
    return None


def _run_adversarial_tests(
    loop: "AgentLoop",
    framework: str,
    runner_cmd: str,
    test_rel: str,
) -> Tuple[bool, str]:
    clean_rel = test_rel.replace("\\", "/")
    py_bin = "python" if shutil.which("python") else "python3"
    if framework == "pytest":
        cmd = f"{py_bin} -m pytest -v {shlex.quote(clean_rel)}"
    elif framework == "unittest":
        mod_path = clean_rel[:-3].replace("/", ".") if clean_rel.endswith(".py") else clean_rel
        cmd = f"{py_bin} -m unittest {shlex.quote(mod_path)}"
    else:
        cmd = runner_cmd
    return ExecutionRunner.run_streaming(
        cmd,
        loop.root,
        on_line=lambda ln: loop._emit("cmd_line", ln),
        timeout=loop.config.project.command_timeout,
        extra_prefixes=set(loop.config.project.safe_command_prefixes) | {
            "pytest",
            "python -m pytest",
            "python3 -m pytest",
            "python -m unittest",
            "python3 -m unittest",
        },
        denied_patterns=loop.config.project.denied_command_patterns,
        auto_confirm=True,
        cancel_event=loop._active_cancel_event,
    )


def _extract_vulnerabilities(test_output: str, adv_answer: str) -> List[str]:
    vulns: List[str] = []
    for ln in test_output.splitlines():
        s = ln.strip()
        if s.startswith("FAILED ") or "AssertionError" in s or "Error:" in s or "Exception:" in s:
            vulns.append(s[:160])
    if not vulns and adv_answer:
        for m in re.findall(r"(?:test_[a-zA-Z0-9_]+|Path Traversal|SQLi|Command Injection|ReDoS|SSRF|Race Condition|Overflow)", adv_answer, flags=re.IGNORECASE):
            if m not in vulns:
                vulns.append(m)
    if not vulns and test_output.strip():
        last_lines = [ln.strip() for ln in test_output.splitlines() if ln.strip()][-3:]
        vulns.extend(x[:140] for x in last_lines)
    return list(dict.fromkeys(vulns))[:10]


def _detect_vectors_from_text(text: str) -> List[str]:
    known = (
        ("Path Traversal", r"path\s*traversal|\.\./|\.\.\\|is_relative_to"),
        ("SQLi", r"sql\s*inject|sqli|'\s*or\s*1=1"),
        ("Command Injection", r"command\s*inject|shell\s*inject|;\s*rm|os\.system"),
        ("ReDoS", r"redos|backtrack|catastrophic"),
        ("SSRF", r"ssrf|169\.254|localhost|127\.0\.0\.1"),
        ("Race Condition", r"race\s*condition|thread|concurren|idempoten"),
        ("Boundary / Type", r"boundary|none|null|nan|unicode|overflow|negative|empty"),
    )
    found = [label for label, pat in known if re.search(pat, text, flags=re.IGNORECASE)]
    return found or ["Boundary / Type", "Injection / Bypass"]


def _try_commit_adversarial_test(root: Path, test_rel: str) -> bool:
    if not GitDetector.is_git_repo(root):
        return False
    try:
        st = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=root,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
        if st.returncode != 0:
            return False
        other_dirty = [
            ln for ln in (st.stdout or "").splitlines()
            if ln.strip() and test_rel not in ln.replace("\\", "/")
        ]
        # Автокоммит только теста выполняем лишь когда рабочее дерево не содержит иных несохранённых правок,
        # иначе оставляем его в modified_files для общего коммита (например, в backlog).
        if other_dirty:
            return False
        add_r = subprocess.run(
            ["git", "add", "--", test_rel],
            cwd=root,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
        if add_r.returncode != 0:
            return False
        cm_r = subprocess.run(
            ["git", "commit", "-m", f"test(adversarial): add redteam regression tests ({Path(test_rel).name})"],
            cwd=root,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
        return cm_r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def run_adversarial_duel(
    loop: "AgentLoop",
    task: str,
    state: "AgentState",
    target_files: List[str],
    max_rounds: int = 2,
    *,
    auto_commit: bool = False,
) -> AdversarialResult:
    """Запускает состязательный цикл Red Team (adversary) vs Blue Team (coder)."""
    if loop.depth >= 1:
        return AdversarialResult(
            ok=False,
            status="skipped",
            rounds=0,
            vulnerabilities_found=[],
            adversarial_tests_path=None,
            summary="Состязательный цикл недоступен внутри вложенного субагента.",
        )

    adv_dir = (loop.config.project.adversarial_test_dir or "tests/adversarial").replace("\\", "/").strip("/")
    eff_rounds = max(1, int(max_rounds or loop.config.project.adversarial_max_rounds or 2))

    max_budget = loop.config.budget.max_cost_usd
    if max_budget > 0 and state.total_cost_usd >= max_budget:
        return AdversarialResult(
            ok=False,
            status="skipped",
            rounds=0,
            vulnerabilities_found=[],
            adversarial_tests_path=None,
            summary=f"Состязательная проверка пропущена: бюджет задачи исчерпан (${state.total_cost_usd:.4f} / ${max_budget:.2f}).",
        )

    start_cost = state.total_cost_usd
    clean_targets = [
        loop._norm_rel(f) for f in dict.fromkeys(target_files)
        if str(f).strip() and not _is_adv_test_path(f, adv_dir)
    ]
    diff_text, sig_text = _collect_diff_and_signatures(loop, clean_targets, adv_dir)
    if not clean_targets and diff_text.startswith("(git diff пуст"):
        return AdversarialResult(
            ok=True,
            status="skipped",
            rounds=0,
            vulnerabilities_found=[],
            adversarial_tests_path=None,
            summary="Нет изменённых или целевых файлов для Red Team анализа.",
        )

    framework, runner_cmd = detect_test_framework(loop.root, loop.config)
    stem = _pick_target_stem(clean_targets, adv_dir)
    expected_test_rel = f"{adv_dir}/test_redteam_{stem}.py"

    _emit_adversarial(
        loop,
        round_num=1,
        phase="attack",
        role="adversary",
        message="Формирование векторов атак...",
    )

    adv_prompt = (
        f"[ADVERSARIAL RED TEAM ATTACK]\n"
        f"Исходное ТЗ / задача:\n{task}\n\n"
        f"Тестовый фреймворк проекта: {framework} (команда: {runner_cmd}).\n"
        f"Целевой файл для записи атакующих тестов: `{expected_test_rel}`.\n"
        f"Целевые файлы реализации: {', '.join(clean_targets) or '(см. git diff)'}.\n\n"
        f"--- ТЕКУЩИЙ GIT DIFF ---\n{diff_text}\n\n"
        f"--- СИГНАТУРЫ ЦЕЛЕВЫХ ФАЙЛОВ ---\n{sig_text or '(не найдены)'}\n\n"
        "Задание:\n"
        f"1. Изучи diff и целевые модули (при необходимости используй read_file / grep).\n"
        f"2. Напиши 2–5 детерминированных стресс-тестов в `{expected_test_rel}`, проверяющих уязвимости "
        "(границы/типы, инъекции/Path Traversal/ReDoS/SSRF, состояние/гонки, обход бизнес-логики).\n"
        f"3. Запусти написанные тесты через run_command (`pytest -v {expected_test_rel}` или `{runner_cmd}`).\n"
        "4. Не исправляй production-код — только докажи уязвимости тестами и опиши их в отчёте."
    )

    adv_ok, adv_answer, adv_mod = run_subagent_task(
        loop,
        {"role": "adversary", "task": adv_prompt, "max_steps": 8},
        state,
    )
    test_rel = _find_created_adv_test(loop, expected_test_rel, adv_dir, adv_mod)
    if test_rel is None:
        cost_used = max(0.0, state.total_cost_usd - start_cost)
        status = "error" if not adv_ok else "skipped"
        summary = (
            f"Red Team не создал файл тестов `{expected_test_rel}`.\n{adv_answer}"
            if not adv_ok
            else f"Red Team завершил анализ без создания атакующих тестов.\n{adv_answer}"
        )
        return AdversarialResult(
            ok=adv_ok,
            status=status,
            rounds=1,
            vulnerabilities_found=[],
            adversarial_tests_path=None,
            summary=summary,
            total_cost_usd=cost_used,
        )

    with loop._state_lock:
        if test_rel not in state.modified_files:
            state.modified_files.append(test_rel)

    try:
        test_src = read_source(loop.root / test_rel)
    except (OSError, ValueError):
        test_src = ""
    vectors = _detect_vectors_from_text(adv_answer + "\n" + test_src)

    _emit_adversarial(
        loop,
        round_num=1,
        phase="attack",
        role="adversary",
        message=f"Проверка атакующих тестов ({test_rel}): {', '.join(vectors)}",
        vectors=vectors,
        test_path=test_rel,
    )

    tests_pass, test_out = _run_adversarial_tests(loop, framework, runner_cmd, test_rel)
    if tests_pass:
        if auto_commit:
            _try_commit_adversarial_test(loop.root, test_rel)
        cost_used = max(0.0, state.total_cost_usd - start_cost)
        _emit_adversarial(
            loop,
            round_num=1,
            status="hardened",
            message="Код выдержал атаку Red Team с первой попытки.",
            vectors=vectors,
            vulns_blocked=len(vectors),
            test_path=test_rel,
        )
        return AdversarialResult(
            ok=True,
            status="hardened",
            rounds=1,
            vulnerabilities_found=[],
            adversarial_tests_path=test_rel,
            summary=f"✓ HARDENED (раунд 1): все атакующие тесты `{test_rel}` пройдены с первой попытки.",
            total_cost_usd=cost_used,
        )

    vulns = _extract_vulnerabilities(test_out, adv_answer)
    last_fail_out = test_out

    for round_idx in range(1, eff_rounds + 1):
        _emit_adversarial(
            loop,
            round_num=round_idx,
            phase="defense",
            role="coder",
            message=f"Раунд {round_idx}/{eff_rounds}: устранение найденной уязвимости...",
            vectors=vectors,
            test_path=test_rel,
        )
        fix_prompt = (
            f"[BLUE TEAM DEFENSE — ROUND {round_idx}/{eff_rounds}]\n"
            f"Атакующий тест Red Team (`{test_rel}`) выявил уязвимость или баг в реализации.\n"
            f"Исходная задача:\n{task}\n\n"
            f"Целевые файлы реализации: {', '.join(clean_targets) or '(см. проект)'}\n\n"
            f"--- ВЫВОД УПАВШЕГО ТЕСТА ---\n{last_fail_out[-4000:]}\n\n"
            "КРИТИЧЕСКОЕ ПРАВИЛО:\n"
            f"- ПРАВЬ ТОЛЬКО PRODUCTION-КОД. Модификация или удаление `{test_rel}` и файлов в `{adv_dir}/` ЗАПРЕЩЕНЫ (Anti-Cheat Guard).\n"
            "- Устрани первопричину уязвимости и добейся прохождения как атакующих тестов, так и штатных проверок."
        )

        with loop._state_lock:
            prev_lock = state.active_adversarial_lock
            state.active_adversarial_lock = True
        try:
            coder_ok, coder_ans, _ = run_subagent_task(
                loop,
                {"role": "coder", "task": fix_prompt, "max_steps": 12},
                state,
            )
        finally:
            with loop._state_lock:
                state.active_adversarial_lock = prev_lock

        adv_ok_after, adv_out_after = _run_adversarial_tests(loop, framework, runner_cmd, test_rel)
        std_ok_after, std_out_after = loop.run_verification()
        if adv_ok_after and std_ok_after and coder_ok:
            if auto_commit:
                _try_commit_adversarial_test(loop.root, test_rel)
            cost_used = max(0.0, state.total_cost_usd - start_cost)
            _emit_adversarial(
                loop,
                round_num=round_idx,
                status="hardened",
                message=f"Уязвимости устранены за {round_idx} раунд(а).",
                vectors=vectors,
                vulns_blocked=max(1, len(vulns)),
                test_path=test_rel,
            )
            return AdversarialResult(
                ok=True,
                status="hardened",
                rounds=round_idx,
                vulnerabilities_found=vulns,
                adversarial_tests_path=test_rel,
                summary=(
                    f"✓ HARDENED (раундов защиты: {round_idx}): выявлено проблем={len(vulns)}, "
                    f"все устранены и подтверждены `{test_rel}`."
                ),
                total_cost_usd=cost_used,
            )

        if not adv_ok_after:
            last_fail_out = adv_out_after
            for item in _extract_vulnerabilities(adv_out_after, coder_ans):
                if item not in vulns:
                    vulns.append(item)
        elif not std_ok_after:
            last_fail_out = std_out_after
        else:
            last_fail_out = coder_ans

    cost_used = max(0.0, state.total_cost_usd - start_cost)
    _emit_adversarial(
        loop,
        round_num=eff_rounds,
        status="breached",
        message=f"Уязвимость не устранена за {eff_rounds} раунда(ов).",
        vectors=vectors,
        vulns_blocked=0,
        test_path=test_rel,
    )
    return AdversarialResult(
        ok=False,
        status="breached",
        rounds=eff_rounds,
        vulnerabilities_found=vulns,
        adversarial_tests_path=test_rel,
        summary=(
            f"⚠ BREACHED: за {eff_rounds} раунда(ов) уязвимость не устранена.\n"
            f"Атакующий тест: `{test_rel}`\n"
            f"Векторы/ошибки: {'; '.join(vulns) or 'см. вывод теста'}\n\n"
            f"{last_fail_out[-2000:]}"
        ),
        total_cost_usd=cost_used,
    )
