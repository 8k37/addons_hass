# OpenCode — Home Assistant add-on

[OpenCode](https://opencode.ai) — открытый AI-агент для кода. Аддон запускает
`opencode serve` в контейнере Home Assistant: веб-интерфейс, HTTP API и агент,
который может читать/писать файлы и выполнять команды в рабочей папке.

## Установка и запуск

1. Установите аддон **OpenCode** из магазина дополнений.
2. При необходимости задайте настройки (см. ниже) и запустите аддон.
3. Откройте веб-интерфейс:
   - через панель **OpenCode** в боковом меню Home Assistant (Ingress);
   - или напрямую: `http://<IP-адрес-Home-Assistant>:4096/`.
4. Войдите по паролю сервера. Если опция `password` пустая, пароль
   генерируется при первом запуске, сохраняется в `/data/opencode_password`
   и печатается в логе аддона при старте.

Агент работает в папке `/share/opencode` (опция `workspace_dir`), поэтому она
видна из Samba / File editor / других аддонов. Все данные OpenCode (база
сессий, сохранённые подключения провайдеров, кэш) хранятся в `/data` и
переживают перезапуски и обновления аддона.

## Настройки

| Опция | Описание |
| --- | --- |
| `password` | Пароль сервера (логин для Basic auth — `opencode`). Пусто — случайный пароль в `/data/opencode_password`. |
| `workspace_dir` | Рабочая папка агента (по умолчанию `/share/opencode`). |
| `config_file` | Файл конфигурации OpenCode (по умолчанию `/share/opencode/opencode.jsonc`). При первом запуске создаётся из шаблона. |
| `openai_api_key` | Ключ OpenAI → `OPENAI_API_KEY`. |
| `anthropic_api_key` | Ключ Anthropic → `ANTHROPIC_API_KEY`. |
| `gemini_api_key` | Ключ Google Gemini → `GEMINI_API_KEY` и `GOOGLE_GENERATIVE_AI_API_KEY`. |
| `deepseek_api_key` | Ключ DeepSeek → `DEEPSEEK_API_KEY`. |
| `openrouter_api_key` | Ключ OpenRouter → `OPENROUTER_API_KEY`. |
| `github_token` | Personal access token GitHub → `GH_TOKEN` и `GITHUB_TOKEN`; включает `gh` CLI и `git` по HTTPS. |
| `extra_env` | Список строк `KEY=VALUE` — дополнительные переменные окружения сервера (например, `HTTP_PROXY=http://...`, `GITHUB_TOKEN=...`). |

Ключи провайдеров из опций и `extra_env` передаются в окружение сервера:
OpenCode сам подхватывает стандартные переменные подключённых провайдеров.
Также можно подключить провайдера прямо в веб-интерфейсе (`/connect`), тогда
учётные данные сохранятся в базе в `/data`.

## Авторизация GitHub

В образе установлен GitHub CLI (`gh`). Чтобы агент мог работать с GitHub по
HTTPS (`git clone/pull/push` и команды `gh`), задайте опцию `github_token` —
Personal Access Token (classic или fine-grained) с доступом к нужным
репозиториям. Для классического токена нужны scopes `repo`, `workflow`, а для
полноценной работы `gh` с организациями — ещё `read:org`.

Токен передаётся серверу как `GH_TOKEN` и `GITHUB_TOKEN`, а `git` настраивается
на credential helper `gh auth git-credential`. Проверка:

```bash
gh auth status
git ls-remote https://github.com/<владелец>/<репозиторий>.git
```

Альтернативы:

- указать `GH_TOKEN=<токен>` в `extra_env`;
- выполнить `gh auth login` в терминале агента — конфиг сохранится в
  `/data/.config/gh/hosts.yml`;
- для SSH положите ключ в `/data/.ssh` (`HOME=/data`) и добавьте публичный
  ключ в GitHub.

## Конфигурация OpenCode

Файл `config_file` (по умолчанию `/share/opencode/opencode.jsonc`) — обычный
конфиг OpenCode в формате JSON/JSONC. Пример:

```jsonc
{
  "$schema": "https://opencode.ai/config.json",
  "update": "disable",
  "model": "anthropic/claude-sonnet-5-5",
  "providers": {
    "anthropic": {
      "settings": {
        "apiKey": "{env:ANTHROPIC_API_KEY}"
      }
    }
  }
}
```

Полный список полей — в схеме <https://opencode.ai/config.json> и документации
<https://opencode.ai/docs/config/>. Изменения конфига применяются без
перезапуска (OpenCode следит за файлом). Для внешних провайдеров, не входящих
в каталог OpenCode, используйте секцию `providers` и `extra_env` для ключей.

## Доступ по API и с клиента OpenCode

Сервер требует пароль. Для HTTP-запросов используется Basic auth с логином
`opencode`:

```bash
curl -u opencode:<пароль> http://<IP-адрес-Home-Assistant>:4096/api/info
```

Подключение локального CLI OpenCode к серверу аддона:

```bash
OPENCODE_PASSWORD=<пароль> opencode --server http://<IP-адрес-Home-Assistant>:4096
```

Проверка готовности сервера изнутри/снаружи — эндпоинт `/api/info`.

## Особенности и безопасность

- Аддон работает с `host_network: true`: агенту доступны локальные сервисы по
  `127.0.0.1` и адресам сети Home Assistant. Он выполняет команды оболочки и
  меняет файлы в рабочей папке — используйте пароль и не открывайте порт `4096`
  в интернет без необходимости.
- Порт `4096` доступен напрямую; панель в меню HA открывается через Ingress
  (веб-интерфейс OpenCode поддерживает работу под префиксом). Если панель
  Ingress не отображается в вашем браузере, пользуйтесь прямым адресом.
- Конфиг по умолчанию отключает самообновление OpenCode (`"update": "disable"`):
  версия задаётся образом аддона. После обновления аддона проверьте
  совместимость конфига.
- Меняйте пароль в опции `password` — это также завершает все активные сессии
  веб-интерфейса.

## Обновление версии OpenCode

Версия фиксируется в `opencode/build.yaml` (`OPENCODE_VERSION`) и в
`opencode/config.yaml` (`version`). В образ скачивается готовый
musl-бинарник соответствующей архитектуры из npm-пакета `@opencode/cli-*`.
