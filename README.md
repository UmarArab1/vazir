# vazir

[![Tests](https://github.com/UmarArab1/vazir/actions/workflows/tests.yml/badge.svg)](https://github.com/UmarArab1/vazir/actions/workflows/tests.yml)
[![Python](https://img.shields.io/badge/python-%3E%3D3.10-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

Автономный локальный coding-агент `vazir` (ReAct-цикл, чекпоинты/откаты, LSP-обратная связь, интерактивный CLI на `rich`/`prompt_toolkit`, мультипровайдерный роутер моделей, сохранение сессий и самодиагностика) без обязательных внешних зависимостей.

## Ключевые возможности

- **Интерактивный CLI и REPL:** оформление на `rich` с `Tab`-дополнением команд и `@file`-упоминаний (включая `@path:L1-L2` и `@path#Symbol`) через `prompt_toolkit`, стримингом ответа/мыслей модели и Markdown-рендером.
- **Мультипровайдерный каскад LLM:** поддержка OpenAI, Anthropic, Gemini, OpenRouter и локальной Ollama (с HTTP keep-alive пулом соединений, мгновенным прерыванием зависшего стрима по `Esc`/`Ctrl+C`, автообнаружением локальных и облачных моделей), отображение официальных имён моделей поставщика (`gpt-4.1`, `claude-...`, `gemini-...`), режимы выбора (`auto`, `primary`, `fast`, `manual`).
- **Агенты и субагенты (`run_subagent`):** делегирование подзадач изолированным субагентам (`explorer` на `fast`-модели с параллельным запуском, независимый `reviewer`, `tester`, `coder`, Red Team `adversary` / `red_team` и пользовательские профили `.vazir/agents/*.md`) с суб-бюджетами, контролем глубины и пробросом флага `[TAINT]`.
- **Состязательная верификация «Red Team / Blue Team» (`--adversarial` / `/adversarial`):** двухфазный протокол проверки критичной логики — изолированный субагент `adversary` анализирует `git diff` и генерирует атакующие тесты в `tests/adversarial/test_redteam_*.py` (Path Traversal, инъекции, ReDoS, границы, гонки), после чего `coder` устраняет уязвимости под защитой Anti-Cheat Guard (запрет изменения состязательных тестов).
- **Экономия контекста (`enable_toolset`):** редкие категории инструментов (`net_ops`, `system`, `desktop`) подключаются по требованию, не раздувая каждый запрос; история сжимается с сохранением скелетов редактируемых файлов.
- **GitHub-интеграция для модели:** чтение Issues/PR (включая diff, inline review-комментарии и статусы CI), логов упавших Actions (`gh_run`), поиск по GitHub, чтение удалённых файлов (`gh_blob`), алерты безопасности (`gh_alerts`) и создание Draft PR / комментариев / ревью с подтверждением (через `gh` CLI или REST API с `GITHUB_TOKEN`).
- **Атрибуция и контрибьютинг (Git / GitHub):** гибкие режимы авторства коммитов и PR (`co_author` с трейлером `Co-authored-by` для отображения `Vazir AI` в Contributors на GitHub, `stealth` без упоминаний для NDA-проектов и `bot` от имени бота), опциональная подпись DCO (`Signed-off-by`) и бейдж в описании Pull Request (`pr_badge`).
- **Автономный бэклог (`vazir backlog` / `/backlog`):** решение тикетов из `.ai/tickets/` в отдельных ветках или изолированных `git worktree` (включая параллельный режим `--parallel` и состязательную приёмку `--adversarial`), импорт из GitHub Issues (`--from-github`) и автосоздание Draft PR (`--pr`).
- **Управление сессиями (`SessionManager`):** автоматическое сохранение диалогов, токенов, шагов, стоимости и стека `/undo` по проектам в `~/.config/vazir/sessions`.
- **Самодиагностика и проверка ключей (`vazir doctor` / `/doctor`, `POST /api/keys/test`):** проверка конфигов, переменных окружения API-ключей, доступности Ollama, git и LSP-серверов; в Web UI — валидация каждого провайдера (включая `GITHUB_TOKEN`) в 1 клик без списания токенов на генерацию.
- **Безопасные правки с чекпоинтами:** атомарная запись файлов (с сохранением CRLF/LF), откат всей задачи (`/undo`), пошаговый откат (`/rewind`), интерактивное подтверждение правок (`--confirm-edits`), защита путей/секретов и автоматическая редакция токенов (`redact_secrets`) в выводе инструментов.
- **Контекстный движок:** карта кода, дерево проекта, поиск файлов по маскам (`find_files`), `grep`, универсальный экстрактор скелетов (AST для Python и сканер для C-family) со строковыми диапазонами, постоянная память `.ai/NOTES.md`.
- **LSP-обратная связь:** автодиагностика изменённых файлов через LSP-клиент (`pyright-langserver`/`pylsp`, `typescript-language-server`, `rust-analyzer`, `gopls`).
- **Песочница команд:** белый список доверенных команд, усиленная токенная блокировка опасных команд, интерактивный запрос подтверждения и завершение процессов по таймауту.

## Структура репозитория

```text
vazir/
├── cli.py              # Парсер CLI аргументов, запуск REPL, skills, backlog и одноразовых задач
├── cli_commands.py     # Обработка slash-команд интерактивного CLI и пользовательских команд
├── cli_ui.py           # Таблицы rich, справка и табовое меню настроек /settings
├── ui.py               # Вывод на rich (diff, Markdown, стриминг) с fallback на stdout
├── defaults/           # Встроенные настройки и шаблоны по умолчанию (.json / .md)
├── core/
│   ├── config.py       # Загрузка и слияние многоуровневых конфигов (.json / .toml, AttributionConfig)
│   ├── doctor.py       # Диагностика окружения, ключей, Ollama и LSP
│   ├── safety.py       # Менеджер чекпоинтов, откат задач (/undo, /rewind)
│   ├── security.py     # Фильтры секретов, redact_secrets и проверка путей (is_secret, resolve_inside)
│   ├── sessions.py     # Сохранение, загрузка и Markdown-экспорт сессий (SessionManager)
│   ├── settings_service.py # Общий сервис применения настроек для CLI и Web UI
│   ├── setup_wizard.py # Мастер настройки, хранилище credentials.json и test_provider_key()
│   ├── updater.py      # Проверка обновлений и самообновление из GitHub Releases
│   └── __init__.py
├── context/
│   ├── extensions.py   # Загрузчик навыков SKILL.md, команд, агентов, расширений и хуков
│   ├── mapper.py       # Сканирование проекта, рендер дерева файлов, GitDetector
│   ├── notes.py        # Управление локальной памятью проекта (.ai/NOTES.md) и VAZIR.md/AGENTS.md
│   ├── skeleton.py     # Универсальный AST/C-family экстрактор скелетов кода и импортов
│   └── __init__.py
├── tools/
│   ├── fs.py           # Файловые инструменты (read, write, patch, replace_symbol, grep, diff)
│   ├── git_commit_helper.py # Форматирование коммитов (Co-authored-by / DCO / bot) и бейдж PR
│   ├── github.py       # Инструменты GitHub (gh CLI + REST API fallback с GITHUB_TOKEN и PR badge)
│   ├── lsp.py          # JSON-RPC клиент к pyright / tsserver / rust-analyzer / gopls
│   ├── mcp.py          # Zero-dependency MCP-клиент (stdio и Streamable HTTP)
│   ├── net.py          # Веб/сетевые инструменты (web_fetch, web_search, http_request, ssh, ports)
│   ├── runner.py       # Выполнение команд в песочнице с лимитами и стримингом
│   ├── system.py       # Системные инструменты ОС и BackgroundTaskManager
│   ├── desktop.py      # Визуальный контроль ОС (скриншоты, UI tree, ввод)
│   └── __init__.py
├── backlog.py          # Решатель тикетов из .ai/tickets/ или GitHub Issues (ветки / worktree / PR)
├── web.py              # Состояние WebAppState, SSE-вещание, автоподбор порта и запуск Web UI
├── web_console.py      # Интерактивная системная терминальная сессия (PTY / ConPTY / pipe) для Web UI
├── web_routes.py       # HTTP/SSE диспетчер Web UI (делегирует в web_handlers/*)
├── web_handlers/       # Доменные обработчики (sessions, settings, git, tickets, tasks)
├── web_static/         # Модульный фронтенд (index/settings/tickets.html, partials/, js/, icons, PWA)
└── agent/
    ├── adversarial.py  # Оркестратор состязательного цикла Red Team / Blue Team (run_adversarial_duel)
    ├── loop.py         # Автономный ReAct-цикл (LLM -> Tool Call -> LSP check -> Verification + Anti-Cheat Guard)
    ├── router.py       # Мультипровайдерный роутер моделей с каскадом, отменой и стримингом
    ├── providers/      # Адаптеры OpenAI, Anthropic, Gemini, Ollama, HTTP keep-alive пул и discovery
    ├── context_manager.py # Автоконтекст, @path:L1-L2/#Symbol, сжатие истории и Prompt Cache
    ├── subagents.py    # Изолированные субагенты (explorer, reviewer, tester, coder, adversary, .vazir/agents/*.md)
    ├── tool_registry.py # Реестр и диспетчер инструментов с секрет-редакцией
    ├── tool_schemas.py # JSON-схемы инструментов и отложенные наборы DEFERRED_TOOLSETS
    ├── history.py      # Утилиты подсчёта токенов и целостности пар tool_calls
    └── __init__.py
```

## Установка

### Вариант 1: Установка одной командой (Python не требуется)

**Windows (PowerShell):**
```powershell
irm https://raw.githubusercontent.com/UmarArab1/vazir/main/install.ps1 | iex
```

**Linux / macOS (Bash):**
```bash
curl -fsSL https://raw.githubusercontent.com/UmarArab1/vazir/main/install.sh | sh
```

### Вариант 2: Скачать готовый бинарник вручную
Вы можете скачать автономный исполняемый файл для вашей ОС (Windows x64, Linux x64, macOS arm64/x64) со страницы [GitHub Releases](https://github.com/UmarArab1/vazir/releases).

### Вариант 3: Для разработчиков (через Python / pip)
```bash
# Базовая установка (только стандартная библиотека Python >= 3.10)
pip install -e .

# Интерактивный CLI с цветным интерфейсом (rich) и Tab-дополнением (prompt_toolkit)
pip install -e ".[cli]"

# Полная установка для разработки (rich + prompt_toolkit + tomli для Python 3.10 + pytest)
pip install -e ".[cli,toml,dev]"
```

## Обновление (`vazir update`)

Если у вас установлена бинарная версия, обновите её до последней актуальной с помощью команды:
```bash
vazir update
```

## Запуск и флаги CLI

```bash
# Интерактивный CLI / REPL
vazir
vazir -c                        # продолжить последнюю сессию
vazir --resume <id|№>           # возобновить конкретную сессию
python -m vazir.cli
python main.py

# Автогенерация .vazir.json и VAZIR.md под стек проекта
vazir init

# Одноразовый автономный запуск, состязательная проверка и пайпы (stdin -> --json)
vazir "добавь unit-тесты для модуля config"
vazir --adversarial "реализуй обработчик платежей"
git diff | vazir --plan "найди баги"
vazir --json "найди TODO"

# Установка и управление навыками (совместимо со структурой vercel-labs/skills, anthropics/skills и др.)
vazir skills add https://github.com/vercel-labs/skills --skill find-skills
vazir skills add owner/repo --list
vazir skills add ./local-skills --project
vazir skills remove find-skills

# Пакетное решение тикетов (включая GitHub Issues, git worktree, Red/Blue Team и авто-PR)
vazir backlog --worktree --parallel 2
vazir backlog --adversarial
vazir backlog --from-github --label "vazir" --pr

# Диагностика окружения (и проверка ответа моделей через --ping)
vazir doctor
vazir doctor --ping
```

| Флаг | Описание |
|---|---|
| `task` | Необязательная задача для автономного одноразового запуска |
| `--ping` | Проверить доступность готовых моделей реальным запросом (для `doctor`) |
| `--skill <name>` | Имя навыка при установке через `vazir skills add` (можно указывать несколько раз) |
| `--project`, `-p` | Установить/удалить навык в `.vazir/skills` текущего проекта |
| `--list` | Показать доступные навыки в репозитории без установки |
| `--worktree` | Изолировать задачи `vazir backlog` во временных `git worktree` |
| `--parallel <N>` | Число параллельных воркеров `vazir backlog` (1–4, автоматически включает `worktree`) |
| `--from-github` | Импортировать открытые GitHub Issues в `.ai/tickets/` перед запуском `backlog` |
| `--label <label>` | Фильтр по label для `--from-github` |
| `--pr` | Автоматически пушить ветки и создавать Draft PR после решения тикетов `backlog` |
| `--adversarial`, `-A` | Включить состязательную верификацию Red Team / Blue Team |
| `--classic` | Минималистичный inline CLI (режим по умолчанию) |
| `--config <path>` | Путь к явному файлу конфигурации (`.json` или `.toml`) |
| `--model <name>` | Имя конфигурации модели, ID модели или провайдер |
| `--mode <mode>` | Режим автовыбора моделей (`auto`, `primary`, `fast`, `manual`) |
| `--prompt-mode <mode>` | Выбор системного промпта (`default` или `custom`) |
| `--no-fallback` | Запретить переключение на резервные модели каскада при ошибке |
| `--yes`, `-y` | Автоматически подтверждать команды вне белого списка |
| `--confirm-edits` | Запрашивать подтверждение перед каждой правкой файла |
| `--plan` | Режим планирования / только чтение (без правок файлов и опасных команд) |
| `--access-level <lvl>` | Уровень доступа к ПК (`repo`, `host-read`, `full-control`) |
| `--host-control` | Включить режим `full-control` (процессы, службы, GUI) |
| `--plain` | Отключить `rich`-оформление (чистый текстовый вывод) |
| `--version` | Показать текущую версию `vazir` |

## Команды интерактивного режима (REPL / CLI)

| Команда | Назначение |
|---|---|
| `/help` | Список всех доступных команд |
| `/plan [on\|off]` | Режим планирования (read-only без правок) |
| `/think [auto\|off\|low\|medium\|high]` | Управление глубиной рассуждений модели |
| `/compact` | Ручное сжатие истории диалога через `fast`-модель |
| `/skills [add\|remove]` | Список навыков (`SKILL.md`) или установка из GitHub/папки (`--skill`, `--project`, `--list`) |
| `/review [staged]` | Запустить независимого субагента-ревьюера по текущему `git diff` |
| `/adversarial [file]` | Запустить Red Team атаку (алиас `/duel`) на незакоммиченные изменения или модуль |
| `/backlog [ticket]` | Запустить решение тикетов из `.ai/tickets/` прямо из CLI (алиас `/tickets`, флаги `--worktree`, `--parallel N`, `--adversarial`) |
| `/mcp [import\|reload]` | Статус, импорт и перезагрузка MCP-серверов |
| `/extensions [add\|remove\|reload]` | Управление расширениями и пользовательскими командами |
| `/doctor [--ping]` | Запустить диагностику окружения, зависимостей и (опционально) пинг моделей |
| `/sessions` | Показать список сохранённых сессий проекта |
| `/load [id\|№]` | Загрузить сессию по ID или номеру и показать последние сообщения (алиас: `/session`) |
| `/history [all\|N]` | Показать историю сообщений текущей сессии |
| `/new [title]` | Создать новую сессию |
| `/map` | Карта кодовых файлов проекта |
| `/tree [depth]` | Дерево всех файлов проекта (с ограничением глубины) |
| `/changed` | Список изменённых файлов в `git` |
| `/diff [path]` | Цветной `git diff` рабочей копии (или файла) |
| `/read <path> [s] [e]` | Прочитать файл с номерами строк |
| `/grep <pattern>` | Поиск по коду (регулярное выражение) |
| `/notes` | Показать заметки проекта из `.ai/NOTES.md` |
| `/note <text>` | Добавить заметку в `.ai/NOTES.md` |
| `/checkpoints` | Список сохранённых чекпоинтов |
| `/undo [path]` | Откатить изменения последней задачи агента или восстановить один файл |
| `/retry` | Откатить последний ход и повторить запрос заново |
| `/restore <path> [id]` | Восстановить один файл из последнего/указанного чекпоинта |
| `/checkpoints [id]` | Список чекпоинтов или детали файлов внутри снимка |
| `/rewind [id] [path]` | Откат последнего/указанного чекпоинта или восстановление одного файла |
| `/commit` | Сгенерировать commit message по `git diff --cached` и подтвердить коммит |
| `/release-notes [tag]` | Сгенерировать Markdown release notes по `git log` |
| `/exec <cmd>` (`!<cmd>`) | Выполнить команду через `ExecutionRunner` |
| `/models [refresh]` | Таблица доступных моделей (с именами поставщика и `cooldown`); `refresh` обновляет список из облачных API |
| `/model [name\|№\|auto]` | Выбрать модель по имени, подстроке или номеру (без аргумента — интерактивный выбор) |
| `/mode [auto\|primary\|fast\|manual]` | Режим автовыбора моделей |
| `/fallback [on\|off]` | Переключение резервных моделей каскада |
| `/prompt [default\|custom\|<text>]` | Переключить или задать пользовательский системный промпт |
| `/confirm-edits [on\|off]` | Подтверждение каждой правки перед записью на диск |
| `/access [repo\|host-read\|full-control]` | Уровень доступа к ПК и системным инструментам |
| `/settings [key val]` | Интерактивное табовое меню настроек (вкладки + стрелки) |
| `/delete <id\|№>` | Удалить сохранённую сессию |
| `/export [md\|json] [path]` | Экспортировать текущую сессию в `.md` или `.json` |
| `/cost` | Статистика шагов, токенов (включая кэш и мысли) и стоимости по моделям |
| `/clear` | Очистить историю диалога (чекпоинты `/undo` сохраняются) |
| `/config` | Показать пути к загруженным конфигурационным файлам |
| `/lsp` | Показать обнаруженные локальные LSP-серверы |
| `/exit` / `/quit` | Выход из приложения |

## Конфигурация

`vazir` загружает настройки послойно:
1. Встроенные значения по умолчанию.
2. Персональный конфиг (первый найденный): `~/.config/vazir/config.toml`, `~/.config/vazir/config.json`, `~/.vazir.toml`, `~/.vazir.json`.
3. Проектный конфиг (первый найденный): `.vazir.json`, `.ai/config.json`, `.vazir.toml`, `.ai/config.toml` (либо путь из `--config`).

### Переменные окружения

- Ключи API: `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY` (или `GOOGLE_API_KEY`), `OPENROUTER_API_KEY`, `GITHUB_TOKEN` / `GH_TOKEN` (fallback для GitHub REST API при отсутствии `gh` CLI). Из Web UI и мастера настройки ключи сохраняются локально в `~/.config/vazir/credentials.json` (права `0600` на POSIX) и автоматически маскируются через `redact_secrets`.
- Переопределение моделей/эндпоинтов по умолчанию: `VAZIR_OPENAI_MODEL`, `VAZIR_ANTHROPIC_MODEL`, `VAZIR_GEMINI_MODEL`, `VAZIR_OPENROUTER_MODEL`, `VAZIR_OLLAMA_MODEL`, `OPENAI_BASE_URL`, `ANTHROPIC_BASE_URL`, `GEMINI_BASE_URL`, `OLLAMA_HOST`, `VAZIR_CONFIG_DIR`.

### Пример `.vazir.json`

```json
{
  "budget": {
    "max_steps": 20,
    "max_cost_usd": 1.0,
    "max_context_tokens": 120000,
    "max_tool_output_chars": 16000
  },
  "project": {
    "verification_commands": ["pytest -q"],
    "auto_lsp_check": true,
    "notes_enabled": true,
    "max_checkpoints": 20,
    "command_timeout": 120,
    "adversarial_mode": false,
    "adversarial_test_dir": "tests/adversarial",
    "adversarial_max_rounds": 2,
    "ignore_dirs": [".cache"],
    "safe_command_prefixes": ["poetry run pytest"]
  },
  "attribution": {
    "mode": "co_author",
    "co_author_name": "Vazir AI",
    "co_author_email": "vazir-ai[bot]@users.noreply.github.com",
    "pr_badge": true,
    "dco_signoff": false
  },
  "models": [
    {
      "name": "fast-local",
      "provider": "ollama",
      "model": "qwen2.5-coder:14b",
      "tier": "fast"
    }
  ]
}
```

### Пример `.vazir.toml`

```toml
[budget]
max_steps = 20
max_cost_usd = 1.0

[project]
verification_commands = ["pytest -q"]
auto_lsp_check = true
notes_enabled = true

[attribution]
mode = "co_author" # "co_author" | "stealth" | "bot"
co_author_name = "Vazir AI"
co_author_email = "vazir-ai[bot]@users.noreply.github.com"
pr_badge = true
dco_signoff = false

[[models]]
name = "openai-main"
provider = "openai"
model = "gpt-4.1"
api_key_env = "OPENAI_API_KEY"
cost_per_1k_input = 0.002
cost_per_1k_output = 0.008
tier = "primary"
```

## Совместимость: скиллы, субагенты, команды, расширения, хуки и MCP

- **Навыки (`SKILL.md`):** автоматически подхватываются из `.vazir/skills`, `.agents/skills`, `.claude/skills`, `.gemini/skills`, `.codex/skills`, `.cursor/skills`, `.opencode/skills` (проект перекрывает `~/.config/vazir/skills` и пользовательские каталоги). В системный промпт попадает только индекс; полный текст загружается инструментом `load_skill`. Новые навыки можно устанавливать напрямую из GitHub (как `npx skills add`):
  `vazir skills add https://github.com/vercel-labs/skills --skill find-skills` (поддерживаются `--skill`, `--list`, `--project`, `owner/repo` и `/tree/<branch>/<path>`).
- **Профили субагентов (`.vazir/agents/*.md`, `.claude/agents/*.md`, `.codex/agents/*.md`):** Markdown-файлы с YAML frontmatter (`name`, `description`, `tier`, `tools`, `max_steps`, `read_only`), доступные через инструмент `run_subagent` наряду со встроенными ролями `explorer`, `reviewer`, `tester`, `coder`, `adversary` (алиас `red_team`).
- **Пользовательские команды (`.md` / `.toml`):** сканируются из `.vazir/commands`, `.claude/commands`, `.gemini/commands` (с подстановкой `$ARGUMENTS` и `{{args}}`).
- **Правила репозитория:** читаются `VAZIR.md` / `AGENTS.md`, а при их отсутствии — `CLAUDE.md` / `GEMINI.md`.
- **Расширения:** совместимы с манифестами `vazir-extension.json`, `gemini-extension.json`, `.claude-plugin/plugin.json` и `.cursor-plugin/plugin.json` (команда `/extensions add <path|git-url>`), включая вложенные `skills/`, `commands/`, `agents/`, `hooks/` и `.mcp.json`.
- **MCP-серверы (`.mcp.json` / `mcpServers`):** поддержка `stdio` (с фильтрацией секретных переменных окружения хоста) и Streamable HTTP (`url` / `httpUrl`), подстановка `${ENV_VAR}` и импорт командой `/mcp import` из `~/.claude.json`, `~/.gemini/settings.json` и `~/.codex/config.toml`.
- **Хуки:** поддержка `PreToolUse`/`BeforeTool`, `PostToolUse`/`AfterTool`/`after_edit` и `Stop`/`AfterAgent` (JSON через `stdin`, блокировка через `exit code 2` или `{"decision": "deny"}`, подтверждение проектных хуков).

## Локальный Web UI (`vazir web` / `/web`)

Запустить браузерный интерфейс можно командой `vazir web` (или `/web [port]` прямо из REPL). По умолчанию используется `http://127.0.0.1:8765/`; если порт занят, сервер автоматически выбирает ближайший свободный и сообщает об этом в консоль. Доступ защищён одноразовым токеном (`X-Vazir-Token` / `HttpOnly` cookie) и проверкой `Host`/`Origin`.

- **Чат (`index.html`):** стриминг ответов и мыслей, группировка инструментов и шагов субагентов с живым выводом `cmd_line`, переключатель **«Red/Blue Team»** и сворачиваемая карточка состязания через SSE (`[RED TEAM: ATTACK]`, `[BLUE TEAM: DEFENSE]`, `✓ HARDENED` / `⚠ VULNERABILITY DETECTED`) с сохранением истории после перезагрузки страницы, очередь сообщений при занятом агенте, подсветка синтаксиса без внешних библиотек, дерево файлов, просмотрщик с нумерацией строк и выбором диапазона `@path:L1-L2`, отображение официальных имён моделей поставщика, разбивка расходов `cost_by_model`, просмотр живых логов `bg_tasks`, пофайловый Git-модал (`Unified` / `Split` + авто-коммит), встроенный системный терминал, сохранение превью скриншотов, очистка `?token=` из адресной строки и автопереподключение SSE (`reconnecting…`).
- **Настройки (`settings.html`):** вкладки «Модели и роутинг», выделенная вкладка **«API-ключи и доступ»** (карточки для OpenAI, Anthropic, Gemini, OpenRouter, Ollama и GitHub `GITHUB_TOKEN`, маскировка/показ ключа, кастомный `Base URL`, кнопка **«Проверить связь»** через `POST /api/keys/test`, ссылки «Получить ключ ↗» и очистка всех ключей через `POST /api/keys/clear`), «Агент и бюджет» (включая блок **«Контрибьютинг в Git & GitHub»**: режимы `co_author` / `stealth` / `bot`, `pr_badge`, `dco_signoff`, имя/email соавтора через `POST /api/settings/attribution`), системного промпта и `.ai/NOTES.md`, интерфейса, а также управление MCP (включая импорт), расширениями, хуками и запуском `Doctor --ping`.
- **Тикеты (`tickets.html`):** создание, редактирование и удаление `.md`-тикетов в `.ai/tickets/`, импорт открытых GitHub Issues в бэклог, автономный запуск `run_backlog` (с опцией **«Red/Blue Team»**) в изолированном цикле со стримингом шагов и модалкой подтверждения прямо на вкладке тикетов, просмотр `git log` / `git diff` веток `vazir/*`, merge/удаление ветки и создание Draft PR.
- **PWA:** подключён `manifest.webmanifest` — интерфейс можно установить из Chrome/Edge как отдельное окно приложения.

| Горячая клавиша | Действие |
|---|---|
| `Ctrl+Enter` / `Enter` | Отправить сообщение (или поставить в очередь во время работы агента) |
| `Ctrl+K` | Универсальная палитра (команды, файлы, сессии, модели) |
| `Ctrl+V` | Вставить скриншот из буфера обмена |
| `Esc` | Закрыть меню/модал или остановить выполняющуюся задачу |

## Тесты и проверка кода

```bash
pytest -v
ruff check --select E9,F63,F7,F82,F401 vazir tests
```

## Лицензия

Проект распространяется под лицензией [MIT](LICENSE).
