# 8k37 Home Assistant Add-ons & Integrations

Домашний репозиторий: аддоны для Home Assistant и кастомная интеграция.

## Состав

| Компонент | Что это |
|---|---|
| [`vkbot/`](vkbot/) | Аддон: VK-бот с персистентной очередью сообщений (текст, фото, видео), веб-интерфейсом и HTTP API |
| [`custom_components/vkbot/`](custom_components/vkbot/) | Интеграция HA (HACS): notify-сущность, сенсоры статистики, сервис `vkbot.send` |
| [`mihomo/`](mihomo/) | Аддон: Mihomo (Clash Meta) — HTTP/SOCKS5 прокси с внешней панелью |
| [`3x-ui/`](3x-ui/) | Аддон: панель управления Xray (Vmess, Vless, Trojan, ...) |

## Установка аддонов

1. Home Assistant → Настройки → Дополнения → Магазин дополнений → три точки → Репозитории
2. Добавьте `https://github.com/8k37/addons_hass`
3. Обновите список и установите нужный аддон

## Установка интеграции VK Bot (HACS)

1. HACS → три точки → Пользовательский репозиторий → категория «Integration» → `https://github.com/8k37/addons_hass`
2. Установите «VK Bot», перезапустите HA
3. Настройки → Устройства и службы → Добавить интеграцию → «VK Bot»

Подробности — в [vkbot/DOCS.md](vkbot/DOCS.md).
