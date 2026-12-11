#!/usr/bin/env bash
#
# Удаление LayoutFix (без удаления конфига; --purge удаляет и его).
#
set -euo pipefail

PREFIX="${LAYOUTFIX_PREFIX:-${PREFIX:-$HOME/.local}}"
INSTALL_DIR="$PREFIX/share/layoutfix"
CONFIG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/layoutfix"
AUTOSTART_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/autostart"
PIDFILE="$HOME/.cache/layoutfix.pid"
PURGE=0

for arg in "$@"; do
    case "$arg" in
        --purge) PURGE=1 ;;
        -h|--help)
            sed -n '2,6p' "$0"
            exit 0 ;;
        *)
            echo "Неизвестный аргумент: $arg" >&2
            exit 2 ;;
    esac
done

say() { printf ' * %s\n' "$*"; }

if [ -f "$PIDFILE" ]; then
    pid="$(cat "$PIDFILE" 2>/dev/null || true)"
    if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
        kill "$pid" 2>/dev/null || true
        say "демон остановлен (pid $pid)"
    fi
    rm -f "$PIDFILE"
fi

rm -f "$AUTOSTART_DIR/layoutfix.desktop"
say "автозапуск удалён"

DESKTOP_DIR="$(xdg-user-dir DESKTOP 2>/dev/null || echo "$HOME/Desktop")"
rm -f "$DESKTOP_DIR/layoutfix-start.desktop" "$DESKTOP_DIR/layoutfix-stop.desktop"
say "ярлыки на рабочем столе удалены"

if [ -d "$INSTALL_DIR" ]; then
    rm -rf "$INSTALL_DIR"
    say "удалено $INSTALL_DIR"
fi

if [ "$PURGE" = "1" ]; then
    rm -rf "$CONFIG_DIR"
    rm -f "$HOME/.cache/layoutfix.log"
    say "конфигурация и журнал удалены"
else
    say "конфиг $CONFIG_DIR/config.ini сохранён (--purge — удалить)"
fi
