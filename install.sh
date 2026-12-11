#!/usr/bin/env bash
#
# Установка LayoutFix в домашний каталог (права root не нужны).
#
#   ./install.sh                — установить, запустить и создать ярлыки
#   ./install.sh --no-start     — только установить
#   ./install.sh --no-launchers — без ярлыков на рабочем столе
#   ./install.sh --autostart    — дополнительно добавить в автозапуск
#   PREFIX=/opt/layoutfix ./install.sh
#
set -euo pipefail

PREFIX="${LAYOUTFIX_PREFIX:-${PREFIX:-$HOME/.local}}"
INSTALL_DIR="$PREFIX/share/layoutfix"
CONFIG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/layoutfix"
AUTOSTART_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/autostart"
KIT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PYTHON="${PYTHON:-python3}"
START=1
LAUNCHERS=1
AUTOSTART=0

for arg in "$@"; do
    case "$arg" in
        --no-start) START=0 ;;
        --no-launchers) LAUNCHERS=0 ;;
        --autostart) AUTOSTART=1 ;;
        -h|--help)
            sed -n '2,11p' "$0"
            exit 0 ;;
        *)
            echo "Неизвестный аргумент: $arg" >&2
            exit 2 ;;
    esac
done

say()  { printf ' * %s\n' "$*"; }
die()  { printf 'ОШИБКА: %s\n' "$*" >&2; exit 1; }

[ -x "$(command -v "$PYTHON")" ] || die "не найден $PYTHON"

say "проверяю зависимости"
"$PYTHON" - "$KIT_DIR" <<'PY'
import ctypes, os, sys
kit = sys.argv[1]
missing = []
for name in ('libX11.so.6', 'libXtst.so.6', 'libxkbcommon.so.0'):
    try:
        ctypes.CDLL(name)
    except OSError:
        missing.append(name)
sys.path.insert(0, os.path.join(kit, 'vendor'))
try:
    import Xlib  # noqa: F401
except Exception as exc:
    die_xlib = str(exc)
    print('ОШИБКА: python-xlib из комплекта не импортируется: %s' % die_xlib)
    sys.exit(1)
if missing:
    print('ОШИБКА: не найдены библиотеки: %s' % ', '.join(missing))
    print('Установите их, например: sudo apt install libx11-6 libxtst6 libxkbcommon0')
    sys.exit(1)
PY

if ! command -v setxkbmap >/dev/null 2>&1; then
    say "внимание: setxkbmap не найден — раскладки нужно задать в конфиге"
fi

say "копирую файлы в $INSTALL_DIR"
mkdir -p "$INSTALL_DIR"
cp -r "$KIT_DIR/layoutfix.py" "$KIT_DIR/vendor" "$KIT_DIR/dicts" \
      "$KIT_DIR/config.ini.example" "$KIT_DIR/README.md" "$INSTALL_DIR/"
chmod +x "$INSTALL_DIR/layoutfix.py"

if [ ! -f "$CONFIG_DIR/config.ini" ]; then
    mkdir -p "$(dirname "$CONFIG_DIR/config.ini")"
    cp "$KIT_DIR/config.ini.example" "$CONFIG_DIR/config.ini"
    say "создан конфиг $CONFIG_DIR/config.ini"
fi

PIDFILE="$HOME/.cache/layoutfix.pid"

# --- автозапуск (только по явной просьбе) ---------------------------------
if [ "$AUTOSTART" = "1" ]; then
    mkdir -p "$AUTOSTART_DIR"
    cat > "$AUTOSTART_DIR/layoutfix.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=LayoutFix
Comment=Автоматическое переключение раскладки и исправление слова (X11)
Exec=$PYTHON $INSTALL_DIR/layoutfix.py
TryExec=$PYTHON
Terminal=false
NoDisplay=true
X-GNOME-Autostart-enabled=true
EOF
    say "автозапуск: $AUTOSTART_DIR/layoutfix.desktop"
else
    # по умолчанию автозапуск не используется — запускать ярлыком
    rm -f "$AUTOSTART_DIR/layoutfix.desktop"
fi

# --- ярлыки на рабочем столе ----------------------------------------------
if [ "$LAUNCHERS" = "1" ]; then
    DESKTOP_DIR="$(xdg-user-dir DESKTOP 2>/dev/null || echo "$HOME/Desktop")"
    mkdir -p "$DESKTOP_DIR"
    cat > "$DESKTOP_DIR/layoutfix-start.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=LayoutFix — запуск
Comment=Запустить демон автопереключения раскладки
Exec=$PYTHON $INSTALL_DIR/layoutfix.py
TryExec=$PYTHON
Icon=input-keyboard
Terminal=false
Categories=Utility;
EOF
    cat > "$DESKTOP_DIR/layoutfix-stop.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=LayoutFix — остановка
Comment=Остановить демон автопереключения раскладки
Exec=$PYTHON $INSTALL_DIR/layoutfix.py --stop
TryExec=$PYTHON
Icon=process-stop
Terminal=false
Categories=Utility;
EOF
    chmod +x "$DESKTOP_DIR/layoutfix-start.desktop" "$DESKTOP_DIR/layoutfix-stop.desktop"
    if command -v gio >/dev/null 2>&1; then
        gio set "$DESKTOP_DIR/layoutfix-start.desktop" metadata::trusted true 2>/dev/null || true
        gio set "$DESKTOP_DIR/layoutfix-stop.desktop" metadata::trusted true 2>/dev/null || true
    fi
    say "ярлыки: $DESKTOP_DIR/layoutfix-start.desktop, layoutfix-stop.desktop"
fi

# --- запуск ----------------------------------------------------------------
if [ "$START" = "1" ]; then
    say "запускаю демон"
    if [ -f "$PIDFILE" ]; then
        old="$(cat "$PIDFILE" 2>/dev/null || true)"
        if [ -n "$old" ] && kill -0 "$old" 2>/dev/null; then
            kill "$old" 2>/dev/null || true
            sleep 1
        fi
    fi
    rm -f "$PIDFILE"
    nohup "$PYTHON" "$INSTALL_DIR/layoutfix.py" >/dev/null 2>&1 &
    sleep 1
    if [ -f "$PIDFILE" ] && kill -0 "$(cat "$PIDFILE")" 2>/dev/null; then
        say "демон запущен (pid $(cat "$PIDFILE"))"
    else
        say "внимание: демон не поднялся — проверьте журнал и зависимость AT-SPI"
        say "диагностика: $PYTHON $INSTALL_DIR/layoutfix.py --check"
    fi
else
    say "демон не запускался (--no-start); запустить: $PYTHON $INSTALL_DIR/layoutfix.py"
fi

cat <<EOF

Готово. Полезное:
  конфиг:    $CONFIG_DIR/config.ini
  журнал:    ~/.cache/layoutfix.log
  проверка:  $PYTHON $INSTALL_DIR/layoutfix.py --check
  остановка: $PYTHON $INSTALL_DIR/layoutfix.py --stop
EOF
