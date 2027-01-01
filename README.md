# 8k37 Home Assistant Add-ons

Домашний репозиторий аддонов для Home Assistant.

## Состав

| Компонент | Что это |
|---|---|
| [`mihomo/`](mihomo/) | Аддон: Mihomo (Clash Meta) — HTTP/SOCKS5 прокси с веб-панелью metacubexd, режим шлюза (прозрачный перехват), подписки, сторож трафика. Домены ChatGPT/OpenAI, Google AI Studio и Meta Quest можно направить через FoxyVPN (опция `foxyvpn_upstream`) |
| [`foxyvpn/`](foxyvpn/) | Аддон: FoxyVPN — локальный SOCKS5 (порт 1080) через Firefox VPN (Mozilla Guardian): HTTP/2 CONNECT-туннель к сети Fastly. Логин headless (креды через переменные окружения), импорт готовых токенов (`tokens_json`/`tokens_file`), обход Fastly anti-bot через cookie из браузера (опция `cookies`) |
| [`3x-ui/`](3x-ui/) | Аддон: панель управления Xray (Vmess, Vless, Trojan, ...) |
| [`agentgateway/`](agentgateway/) | Аддон: agentgateway — AI-шлюз для LLM (OpenAI, Anthropic, Gemini, ...) и MCP со встроенной веб-панелью (панель открывается через Ingress HA) |
| [`opencode/`](opencode/) | Аддон: OpenCode server — AI-агент для кода с веб-интерфейсом (панель HA/Ingress и порт 4096), HTTP API и рабочим каталогом в `/share/opencode` |
| [`vkbot/`](vkbot/) | Аддон: VK-бот с персистентной очередью сообщений (текст, фото, видео), веб-интерфейсом и HTTP API |
| [`custom_components/vkbot/`](custom_components/vkbot/) | Интеграция HA (HACS): notify-сущность, сенсоры статистики, сервис `vkbot.send` |

## Установка аддонов

1. Home Assistant → Настройки → Дополнения → Магазин дополнений → три точки → Репозитории
2. Добавьте `https://github.com/8k37/addon_mihomo`
3. Обновите список и установите нужный аддон

## Установка интеграции VK Bot (HACS)

1. HACS → три точки → Пользовательский репозиторий → категория «Integration» → `https://github.com/8k37/addon_mihomo`
2. Установите «VK Bot», перезапустите HA
3. Настройки → Устройства и службы → Добавить интеграцию → «VK Bot»

## Связка Mihomo + FoxyVPN (ChatGPT/OpenAI, AI Studio и Meta Quest через FoxyVPN)

Схема: домены ChatGPT/OpenAI, Google AI Studio и Meta Quest (магазин, загрузка игр, вход в аккаунт, CDN) уходят в интернет через туннель Firefox VPN, остальной трафик — как настроено в Mihomo.

1. **FoxyVPN**: войдите в аккаунт Firefox (см. [foxyvpn/DOCS.md](foxyvpn/DOCS.md)). Если Fastly отдаёт captcha — решите её в браузере на https://accounts.firefox.com/ и вставьте cookie из DevTools (F12 → Network → первый запрос → `cookie:`) в опцию `cookies`, либо вставьте готовый токен в `tokens_json`
2. **Mihomo**: включите `gateway_mode`, опция `foxyvpn_upstream: 127.0.0.1:1080` (по умолчанию) — аддон сам добавит SOCKS5-прокси FoxyVPN, сниффер TLS SNI и правила `DOMAIN-SUFFIX` (chatgpt.com, openai.com, oaistatic.com, oaiusercontent.com, sora.com, chat.com; AI Studio: aistudio.google.com, makersuite.google.com, ai.google.dev, generativelanguage.googleapis.com, alkalimakersuite-pa.clients6.google.com; Meta Quest: meta.com, oculus.com, oculuscdn.com, facebook.com, facebook.net, fbcdn.net, fbcdn.com, fb.com, fb.me, fbsbx.com, facebook-hardware.com, messenger.com, m.me, msngr.com, crashlytics.com). Для всего трафика очков Meta Quest по MAC укажите `foxyvpn_quest_mac` (по умолчанию `B4:17:A8:C8:DB:02`) — аддон создаст отдельный listener `foxy-quest` (:7894) с выходом в FoxyVPN и iptables-правило REDIRECT по MAC (нужен `gateway_mode` и прямая L2-доступность очков для хоста HA)
3. **Маршрутизация**: трафик к этим доменам должен приходить на хост HA. Либо укажите на клиентах шлюз = IP хоста HA, либо на MikroTik добавьте домены в address-list, который маршрутизируется на HA (в нашей сети — `to_vpn_list` → `to_vpn_table` → 192.168.88.254)

Подробности — в [mihomo/README.md](mihomo/README.md) и [foxyvpn/DOCS.md](foxyvpn/DOCS.md).
