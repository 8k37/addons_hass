# agentgateway — Home Assistant add-on

[agentgateway](https://github.com/agentgateway/agentgateway) — открытый AI-шлюз (Rust) для LLM и MCP.
Он даёт единый HTTP-порт для OpenAI/Anthropic/Gemini-совместимых запросов, MCP-серверов и
обычных HTTP-маршрутов, а также встроенную веб-панель для настройки моделей, провайдеров,
MCP-серверов, политик и аналитики.

## Первый запуск

1. Установите аддон и запустите его.
2. При первом старте автоматически создаётся конфиг `/share/agentgateway/config.yaml`
   (его можно править вручную или через веб-панель).
3. Откройте веб-панель: иконка **Agent Gateway** в боковой панели Home Assistant
   (Ingress) или напрямую `http://<IP-адрес-Home-Assistant>:4000/ui/`.
   Там же доступна страница **LLM → Client Setup** с готовыми сниппетами для OpenCode,
   Claude Code, Cursor, OpenAI SDK и т.д.

Шлюз по умолчанию слушает порт **4000** и отдаёт на нём:

- `/ui/` — веб-панель управления;
- `/v1/chat/completions`, `/v1/messages` и другие LLM-эндпоинты;
- `/mcp` — MCP-эндпоинт (если настроены MCP-серверы);
- обычные HTTP-маршруты (если настроены `routes`).

## Опции

| Опция | Описание |
| --- | --- |
| `config_file` | Путь к файлу конфигурации (по умолчанию `/share/agentgateway/config.yaml`). Каталог создаётся автоматически. |
| `openai_api_key` | Ключ OpenAI; экспортируется в `OPENAI_API_KEY`. |
| `anthropic_api_key` | Ключ Anthropic; экспортируется в `ANTHROPIC_API_KEY`. |
| `gemini_api_key` | Ключ Google Gemini; экспортируется в `GEMINI_API_KEY`. |
| `deepseek_api_key` | Ключ DeepSeek; экспортируется в `DEEPSEEK_API_KEY`. |
| `openrouter_api_key` | Ключ OpenRouter; экспортируется в `OPENROUTER_API_KEY`. |
| `extra_env` | Дополнительные переменные окружения списком строк `KEY=VALUE` (например, `GITHUB_PERSONAL_ACCESS_TOKEN=...`, `AWS_ACCESS_KEY_ID=...`, `SESSION_KEY=...`). |

Ключи провайдеров можно не указывать в опциях, а прописать значения прямо в конфиге.
Но надёжнее задавать их через опции/`extra_env` и ссылаться в конфиге как
`apiKey: $OPENAI_API_KEY` — тогда секреты не попадают в файл конфигурации.

## Пример: OpenAI-совместимый LLM

После запуска достаточно добавить в `/share/agentgateway/config.yaml` секцию `llm`
(или сделать то же самое в веб-панели):

```yaml
# yaml-language-server: $schema=https://agentgateway.dev/schema/config
config:
  database:
    url: sqlite:///data/data.db

gateways:
  default:
    port: 4000

ui:
  gateways: default

llm:
  providers:
  - name: openai
    provider: openAI
    params:
      apiKey: $OPENAI_API_KEY
  models:
  - name: gpt-4o-mini
    provider:
      reference: openai
    params:
      model: gpt-4o-mini
```

Проверка:

```bash
curl http://<IP-адрес-Home-Assistant>:4000/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{
    "model": "gpt-4o-mini",
    "messages": [{"role": "user", "content": "Привет!"}]
  }'
```

В клиентах (OpenCode, Cursor, OpenAI SDK и т.п.) укажите:

- Base URL: `http://<IP-адрес-Home-Assistant>:4000/v1`
- API key: любой непустой (или виртуальный ключ, если включили политику `apiKey`)
- Model: имя модели из конфига (например, `gpt-4o-mini`)

## Пример: MCP

```yaml
mcp:
  targets:
  - name: server-everything
    mcp:
      host: http://<адрес-MCP-сервера>:3005/mcp
```

MCP-эндпоинт шлюза: `http://<IP-адрес-Home-Assistant>:4000/mcp`.
Для stdio-MCP-серверов (запуск команды внутри контейнера) учитывайте, что в образе
аддона нет Node.js/Python — используйте HTTP-MCP-серверы или устанавливайте нужные
команды в конфиге через доступные в контейнере утилиты.

## Хранение данных

- Конфигурация: `/share/agentgateway/config.yaml` (внутри HA — `/share/agentgateway/`).
  Файл сохраняется при обновлениях аддона. В режиме по умолчанию (`file`) изменения из
  веб-панели записываются прямо в этот файл.
- База SQLite: `/data/data.db` (аналитика, логи запросов, история). Сохраняется в `/data` аддона.
- Ключ шифрования MCP-сессий генерируется один раз и хранится в `/data/session_key`.
  Его можно переопределить через `extra_env` (`SESSION_KEY=<64 hex-символа>` или `disabled`).

## Сеть и безопасность

- Аддон работает с `host_network: true`, поэтому шлюз и все порты, указанные в конфиге
  (`gateways.<name>.port`), доступны напрямую на IP-хосте Home Assistant. Порт `4000`
  объявлен в аддоне для кнопки «Открыть веб-интерфейс».
- По умолчанию у веб-панели и шлюза **нет авторизации** — они доступны всем в локальной сети.
  Не публикуйте порт 4000 в интернет. Для защиты панели настройте `ui.policies`
  (basicAuth, JWT, OIDC) — см. https://agentgateway.dev/docs/standalone/latest/documentation/setup/ui/secure-ui/
- Если меняете порт шлюза в конфиге, веб-панель будет доступна на новом порту
  (`http://<IP-HA>:<новый-порт>/ui/`).
- Аддон не открывает веб-панель напрямую из HA UI по старой схеме: панель
  доступна через **Ingress** — иконка «Agent Gateway» в боковой панели HA
  (или кнопка на странице аддона). Прямой доступ: `http://<IP-HA>:4000/ui/`.
  Ingress работает через встроенный прокси аддона (порт `4010`): он
  переписывает `<base href>` панели под ingress-префикс `/api/hassio_ingress/<token>/`.

## Версия agentgateway

Аддон собирается из официального релиза
[agentgateway/agentgateway](https://github.com/agentgateway/agentgateway/releases).
Доступны архитектуры `amd64` и `aarch64` (для них есть готовые Linux-бинарники).
Версия задаётся в `agentgateway/build.yaml` (`AGENTGATEWAY_VERSION`) и в
`agentgateway/config.yaml` (`version`).
