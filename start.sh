#!/usr/bin/env bash
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV_PYTHON="$PROJECT_DIR/.venv/bin/python"
ENV_FILE="$PROJECT_DIR/.env"
LOG_DIR="$PROJECT_DIR/logs"
LOG_FILE="$LOG_DIR/bot.log"
PID_FILE="$PROJECT_DIR/bot.pid"
AI_FILES_DIR="/root/ai_files"

ensure_environment() {
    mkdir -p "$LOG_DIR" "$AI_FILES_DIR/temp" "$AI_FILES_DIR/tasks" /app

    # Эмулируем том docker-compose: /root/ai_files -> /app/downloads
    if [ -L /app/downloads ] || [ ! -e /app/downloads ]; then
        ln -sfn "$AI_FILES_DIR" /app/downloads
    elif [ -d /app/downloads ]; then
        echo "[WARN] /app/downloads уже существует как обычная директория (не симлинк на $AI_FILES_DIR)."
    fi

    if [ ! -f "$ENV_FILE" ]; then
        echo "[ERROR] Не найден файл окружения: $ENV_FILE"
        exit 1
    fi

    if [ ! -x "$VENV_PYTHON" ]; then
        echo "[ERROR] Не найдено виртуальное окружение: $VENV_PYTHON"
        exit 1
    fi

    set -a
    # shellcheck disable=SC1090
    source "$ENV_FILE"
    set +a

    export TZ="${TZ:-Europe/Kyiv}"
    export PYTHONUNBUFFERED=1
    export PATH="/root/.local/bin:/root/.gemini/antigravity-cli/bin:/root/.opencode/bin:$PATH"
}

get_pid() {
    if [ ! -f "$PID_FILE" ]; then
        return 1
    fi

    local pid
    pid="$(tr -d '[:space:]' < "$PID_FILE" 2>/dev/null || true)"
    if [[ ! "$pid" =~ ^[0-9]+$ ]]; then
        return 1
    fi

    if kill -0 "$pid" 2>/dev/null && grep -q "bot.py" "/proc/$pid/cmdline" 2>/dev/null; then
        echo "$pid"
        return 0
    fi

    return 1
}

validate_env() {
    if [ -z "${TG_TOKEN:-}" ] || [ "$TG_TOKEN" = "YOUR_TELEGRAM_BOT_TOKEN" ]; then
        echo "[ERROR] Заполните TG_TOKEN в файле $ENV_FILE перед запуском бота."
        exit 1
    fi

    if [ -z "${GEMINI_API_KEY:-}" ] || [ "$GEMINI_API_KEY" = "YOUR_GEMINI_API_KEY" ]; then
        echo "[WARN] GEMINI_API_KEY не задан или содержит заглушку в $ENV_FILE."
    fi

    if [ -z "${ADMIN_ID:-}" ] || [ "$ADMIN_ID" = "YOUR_ADMIN_TELEGRAM_ID" ]; then
        echo "[WARN] ADMIN_ID не задан или содержит заглушку в $ENV_FILE — бот не будет пускать пользователей."
    fi
}

cmd_start() {
    ensure_environment

    local existing_pid
    if existing_pid="$(get_pid)"; then
        echo "[INFO] Бот уже запущен в фоне (PID: $existing_pid)."
        exit 0
    fi

    rm -f "$PID_FILE"
    validate_env

    cd "$PROJECT_DIR"
    if [ -x /usr/local/bin/pinchtab-service ]; then
        /usr/local/bin/pinchtab-service start || echo "[WARN] Не удалось автозапустить PinchTab (бот продолжит работу)."
    fi
    nohup setsid "$VENV_PYTHON" -u "$PROJECT_DIR/bot.py" >> "$LOG_FILE" 2>&1 < /dev/null &
    local new_pid=$!
    echo "$new_pid" > "$PID_FILE"

    sleep 2
    if kill -0 "$new_pid" 2>/dev/null; then
        echo "[OK] Бот запущен в фоне (PID: $new_pid)."
        echo "     Логи: $LOG_FILE"
        echo "     Файлы (/app/downloads): $AI_FILES_DIR"
    else
        echo "[ERROR] Процесс завершился сразу после запуска. Последние строки лога:"
        tail -n 30 "$LOG_FILE" 2>/dev/null || true
        rm -f "$PID_FILE"
        exit 1
    fi
}

cmd_stop() {
    local pid
    if ! pid="$(get_pid)"; then
        echo "[INFO] Бот не запущен."
        rm -f "$PID_FILE"
        return 0
    fi

    echo "[INFO] Останавливаю бота (PID: $pid)..."
    kill "$pid" 2>/dev/null || true

    local i
    for i in $(seq 1 10); do
        if ! kill -0 "$pid" 2>/dev/null; then
            rm -f "$PID_FILE"
            echo "[OK] Бот остановлен."
            return 0
        fi
        sleep 1
    done

    echo "[WARN] Принудительное завершение (SIGKILL)..."
    kill -9 "$pid" 2>/dev/null || true
    rm -f "$PID_FILE"
    echo "[OK] Бот остановлен."
}

cmd_status() {
    local pid
    if pid="$(get_pid)"; then
        echo "[RUNNING] Бот работает в фоне (PID: $pid)."
        ps -p "$pid" -o pid,ppid,etime,cmd --no-headers || true
        if [ -f "$LOG_FILE" ]; then
            echo "--- Последние 10 строк лога ($LOG_FILE) ---"
            tail -n 10 "$LOG_FILE"
        fi
    else
        echo "[STOPPED] Бот не запущен."
        return 1
    fi
}

cmd_logs() {
    if [ ! -f "$LOG_FILE" ]; then
        echo "[INFO] Файл лога пока не создан: $LOG_FILE"
        exit 0
    fi

    if [ "${1:-}" = "-f" ]; then
        tail -n 50 -f "$LOG_FILE"
    else
        tail -n 50 "$LOG_FILE"
    fi
}

ACTION="${1:-start}"
case "$ACTION" in
    start)
        cmd_start
        ;;
    stop)
        cmd_stop
        ;;
    restart)
        cmd_stop
        cmd_start
        ;;
    status)
        cmd_status
        ;;
    logs)
        cmd_logs "${2:-}"
        ;;
    *)
        echo "Использование: $0 {start|stop|restart|status|logs [-f]}"
        exit 1
        ;;
esac
