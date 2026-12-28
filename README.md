# altarina_bot

Telegram-бот и встроенная веб-панель для удалённого управления Linux-сервером и рабочим окружением.

## Возможности

- **Telegram-бот**: AI-ассистент (Gemini), веб-поиск, планировщик задач (`/tasks`), системные команды и логи.
- **Веб-панель (Mini App и standalone-доступ)**:
  - Авторизация через Telegram `initData` или по SSH-ключу **Ed25519** (challenge-response, `Authorization: Bearer`).
  - Мониторинг ресурсов (CPU, RAM, диск).
  - Интерактивный PTY-терминал (`xterm.js`) и редактор сниппетов.
  - Двухпанельный файловый менеджер (`Local` и удалённое/облачное хранилище) с архивами и резервными копиями.
  - Просмотр логов и управление задачами планировщика.
  - Опциональная сессия удалённого рабочего стола **noVNC** (`Xtigervnc` + `XFCE4`) со звуком и динамическим изменением разрешения через `xrandr` (`POST /api/vnc/resize`).

## Структура

- `bot.py` — точка входа Telegram-бота.
- `panel_server.py` — `aiohttp` бэкенд веб-панели, WebSocket-прокси для PTY/noVNC/аудио и SSH-авторизация.
- `fm_backend.py` — бэкенд файлового менеджера.
- `panel_static/` — фронтенд встроенной веб-панели.
- `task.py`, `search.py`, `web_search.py`, `browser_client.py`, `markdown.py` — модули задач, поиска и форматирования.
- `start.sh`, `Dockerfile`, `docker-compose.yml` — скрипты запуска и контейнеризации.

## Быстрый старт

1. Установите зависимости:
   ```bash
   python3 -m venv .venv
   .venv/bin/pip install -r requirements.txt
   ```
2. Создайте файл `.env` с необходимыми переменными (`TG_TOKEN`, `GEMINI_API_KEY` и т. д.).
3. Для входа в веб-панель по SSH-ключу добавьте публичный ключ `ssh-ed25519` в `panel_authorized_keys` (или `~/.ssh/authorized_keys`).
4. Запустите через `./start.sh` или `docker compose up -d --build`.

## Безопасность

Секреты (`.env`), ключи авторизации (`panel_authorized_keys`), логи, runtime-файлы (`.panel_*`, `bot.pid`) и персональные настройки (`panel_prefs.json`, `snippets.json`) исключены из репозитория через `.gitignore`.
