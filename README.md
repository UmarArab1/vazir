# vazir

[![Tests](https://github.com/UmarArab1/vazir/actions/workflows/tests.yml/badge.svg)](https://github.com/UmarArab1/vazir/actions/workflows/tests.yml)
[![Python](https://img.shields.io/badge/python-%3E%3D3.10-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

Автономный локальный coding-агент `vazir` (ReAct-цикл, чекпоинты/откаты, LSP-обратная связь, интерактивный CLI на `rich`/`prompt_toolkit`, мультипровайдерный роутер моделей, сохранение сессий и самодиагностика) без обязательных внешних зависимостей.

## Ключевые возможности

- **Интерактивный CLI и REPL:** оформление на `rich` с `Tab`-дополнением команд и `@file`-упоминаний через `prompt_toolkit`, стримингом ответа/мыслей модели и Markdown-рендером.
- **Мультипровайдерный каскад LLM:** поддержка OpenAI, Anthropic, Gemini, OpenRouter и локальной Ollama (с автообнаружением локальных моделей), режимы выбора (`auto`, `primary`, `fast`, `manual`), стриминг ответа и мыслей модели.
- **Управление сессиями (`SessionManager`):** автоматическое сохранение диалогов, токенов, шагов, стоимости и стека `/undo` по проектам в `~/.config/vazir/sessions`.
- **Самодиагностика окружения (`vazir doctor` / `/doctor`):** проверка конфигов, переменных окружения API-ключей, доступности Ollama, git и LSP-серверов.
- **Безопасные правки с чекпоинтами:** атомарная запись файлов (с сохранением CRLF/LF), откат всей задачи (`/undo`), пошаговый откат (`/rewind`), интерактивное подтверждение правок (`--confirm-edits`) и защита путей/секретов.
- **Контекстный движок:** карта кода, дерево проекта, поиск файлов по маскам (`find_files`), `grep`, универсальный экстрактор скелетов (AST для Python и сканер для C-family) со строковыми диапазонами, постоянная память `.ai/NOTES.md`.
- **LSP-обратная связь:** автодиагностика изменённых файлов через LSP-клиент (`pyright-langserver`/`pylsp`, `typescript-language-server`, `rust-analyzer`, `gopls`).
- **Песочница команд:** белый список доверенных команд, блокировка инъекций, интерактивный запрос подтверждения и завершение процессов по таймауту.

## Структура репозитория

```text
vazir/
├── cli.py              # Парсер CLI аргументов, запуск REPL и одноразовых задач
├── ui.py               # Вывод на rich (diff, Markdown, стриминг) с fallback на stdout
├── defaults/           # Встроенные настройки и шаблоны по умолчанию (.json / .md)
├── core/
│   ├── config.py       # Загрузка и слияние многоуровневых конфигов (.json / .toml)
│   ├── doctor.py       # Диагностика окружения, ключей, Ollama и LSP
│   ├── safety.py       # Менеджер чекпоинтов, откат задач (/undo, /rewind)
│   ├── security.py     # Фильтры секретов и проверка путей внутри проекта (is_secret, resolve_inside)
│   ├── sessions.py     # Сохранение и загрузка сессий (SessionManager / SessionRecord)
│   └── __init__.py
├── context/
│   ├── mapper.py       # Сканирование проекта, рендер дерева файлов, GitDetector
│   ├── notes.py        # Управление локальной памятью проекта (.ai/NOTES.md)
│   ├── skeleton.py     # Универсальный AST/C-family экстрактор скелетов кода
│   └── __init__.py
├── tools/
│   ├── fs.py           # Файловые инструменты (read, write, patch, delete, grep, diff)
│   ├── lsp.py          # JSON-RPC клиент к pyright / tsserver / rust-analyzer / gopls
│   ├── runner.py       # Выполнение команд в песочнице с лимитами и стримингом
│   └── __init__.py
├── backlog.py          # Пакетный решатель тикетов из .ai/tickets/ в отдельных ветках git
├── web.py              # Состояние WebAppState, SSE-вещание, автоподбор порта и запуск Web UI
├── web_routes.py       # HTTP/SSE диспетчер Web UI (делегирует в web_handlers/*)
├── web_handlers/       # Доменные обработчики (sessions, settings, git, tickets, tasks)
├── web_static/         # Модульный фронтенд (index/settings/tickets.html, partials/, js/, icons, PWA)
└── agent/
    ├── loop.py         # Автономный ReAct-цикл (LLM -> Tool Call -> LSP check -> Verification)
    ├── router.py       # Мультипровайдерный роутер моделей с каскадом и стримингом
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

# Одноразовый автономный запуск и пайпы (stdin -> --json)
vazir "добавь unit-тесты для модуля config"
git diff | vazir --plan "найди баги"
vazir --json "найди TODO"

# Диагностика окружения (и проверка ответа моделей через --ping)
vazir doctor
vazir doctor --ping
```

| Флаг | Описание |
|---|---|
| `task` | Необязательная задача для автономного одноразового запуска |
| `--ping` | Проверить доступность готовых моделей реальным запросом (для `doctor`) |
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
| `/skills` | Показать обнаруженные навыки (`SKILL.md`) |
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
| `/exec <cmd>` (`!<cmd>`) | Выполнить команду через `ExecutionRunner` |
| `/models` | Таблица доступных моделей и статус каскада (с `cooldown`) |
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

- Ключи API: `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY` (или `GOOGLE_API_KEY`), `OPENROUTER_API_KEY`.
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
    "ignore_dirs": [".cache"],
    "safe_command_prefixes": ["poetry run pytest"]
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

[[models]]
name = "openai-main"
provider = "openai"
model = "gpt-4.1"
api_key_env = "OPENAI_API_KEY"
cost_per_1k_input = 0.002
cost_per_1k_output = 0.008
tier = "primary"
```

## Совместимость: скиллы, команды, расширения, хуки и MCP

- **Навыки (`SKILL.md`):** автоматически подхватываются из `.vazir/skills`, `.agents/skills`, `.claude/skills`, `.gemini/skills`, `.codex/skills` (проект перекрывает `~/.config/vazir/skills` и пользовательские каталоги). В системный промпт попадает только индекс; полный текст загружается по требованию инструментом `load_skill`.
- **Пользовательские команды (`.md` / `.toml`):** сканируются из `.vazir/commands`, `.claude/commands`, `.gemini/commands` (с подстановкой `$ARGUMENTS` и `{{args}}`).
- **Правила репозитория:** читаются `VAZIR.md` / `AGENTS.md`, а при их отсутствии — `CLAUDE.md` / `GEMINI.md`.
- **Расширения:** совместимы с манифестами `vazir-extension.json`, `gemini-extension.json` и `.claude-plugin/plugin.json` (команда `/extensions add <path|git-url>`).
- **MCP-серверы (`.mcp.json` / `mcpServers`):** поддержка `stdio` (с фильтрацией секретных переменных окружения хоста) и Streamable HTTP (`url` / `httpUrl`), подстановка `${ENV_VAR}` и импорт командой `/mcp import` из `~/.claude.json`, `~/.gemini/settings.json` и `~/.codex/config.toml`.
- **Хуки:** поддержка `PreToolUse`/`BeforeTool`, `PostToolUse`/`AfterTool`/`after_edit` и `Stop`/`AfterAgent` (JSON через `stdin`, блокировка через `exit code 2` или `{"decision": "deny"}`, подтверждение проектных хуков).

## Локальный Web UI (`vazir web` / `/web`)

Запустить браузерный интерфейс можно командой `vazir web` (или `/web [port]` прямо из REPL). По умолчанию используется `http://127.0.0.1:8765/`; если порт занят, сервер автоматически выбирает ближайший свободный и сообщает об этом в консоль. Доступ защищён одноразовым токеном (`X-Vazir-Token` / `HttpOnly` cookie) и проверкой `Host`/`Origin`.

- **Чат (`index.html`):** стриминг ответов и мыслей, группировка инструментов с живым выводом `cmd_line`, очередь сообщений при занятом агенте, подсветка синтаксиса без внешних библиотек, дерево файлов, просмотрщик с нумерацией строк и выбором диапазона `@path:L1-L2`, разбивка расходов `cost_by_model`, просмотр живых логов `bg_tasks`, пофайловый Git-модал (`Unified` / `Split` + авто-коммит), сохранение превью скриншотов и автопереподключение SSE (`reconnecting…`).
- **Настройки (`settings.html`):** вкладки моделей/Ollama, бюджета и безопасности, системного промпта и `.ai/NOTES.md`, интерфейса, а также управление MCP (включая импорт), расширениями, хуками и запуском `Doctor --ping`.
- **Тикеты (`tickets.html`):** создание, редактирование и удаление `.md`-тикетов в `.ai/tickets/`, запуск `run_backlog` с живым SSE-журналом и просмотр `git log` / `git diff` веток `vazir/*`.
- **PWA:** подключён `manifest.webmanifest` — интерфейс можно установить из Chrome/Edge как отдельное окно приложения.

| Горячая клавиша | Действие |
|---|---|
| `Ctrl+Enter` / `Enter` | Отправить сообщение (или поставить в очередь во время работы агента) |
| `Ctrl+K` | Универсальная палитра (команды, файлы, сессии, модели) |
| `Ctrl+V` | Вставить скриншот из буфера обмена |
| `Esc` | Закрыть меню/модал или остановить выполняющуюся задачу |

## Тесты

```bash
pytest -v
```

## Лицензия

Проект распространяется под лицензией [MIT](LICENSE).
