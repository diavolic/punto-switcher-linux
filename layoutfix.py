#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
layoutfix — автопереключение раскладки и исправление последнего слова (X11).

Схема работы
------------
1. Расширение XRecord перехватывает нажатия клавиш (без перехвата ввода —
   события лишь дублируются нашему клиенту).
2. Буквы с последнего разделителя (пробел, знак препинания, Enter) копятся
   в «чанк» — список клавиш (keycode, уровень, Shift).
3. На разделителе слово проверяется словарём hunspell:
     * если слово не существует в текущей раскладке, но существует при
       «перекладывании» тех же клавиш на другую раскладку — значит, забыл
       переключиться;
     * раскладка переключается (XkbLockGroup), слово и разделитель
       перепечатываются через XTest.
4. Перед исправлением проверяется поле ввода через AT-SPI: поля паролей
   (role password-text) и терминалы не трогаются. Если фокус определить
   не удалось — по умолчанию ничего не делается (fail-safe).

Ограничения
-----------
* Только X11 (XRecord/XTest). В Wayland не работает.
* Работают две раскладки; словари должны быть у обеих.
* Приложение, в котором фокус, должно поддерживать AT-SPI, иначе
  поле ввода считается «неизвестным» и исправление пропускается
  (см. unknown_focus_policy в конфиге).
"""

from __future__ import annotations

import argparse
import configparser
import ctypes
import ctypes.util
import logging
import os
import re
import select
import signal
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.realpath(__file__))
VENDOR = os.path.join(HERE, 'vendor')
if os.path.isdir(VENDOR):
    sys.path.insert(0, VENDOR)

try:
    from Xlib import display as xlib_display
    from Xlib.ext import record
except ImportError as exc:  # pragma: no cover - зависит от окружения
    sys.stderr.write(
        'ОШИБКА: не удалось импортировать python-xlib (%s).\n'
        'Положите пакет Xlib в каталог vendor/ рядом с layoutfix.py\n'
        'или установите пакет python3-xlib.\n' % exc)
    raise SystemExit(2)

# ---------------------------------------------------------------- константы

XKB_USE_CORE_KBD = 0x0100
MAX_NODES_PER_WALK = 600           # лимит обхода дерева AT-SPI
WALK_TIMEOUT = 0.6                 # сек

SHIFT_MASK = 0x01
LOCK_MASK = 0x02
CONTROL_MASK = 0x04
ALT_MASK = 0x08                     # Mod1
SUPER_MASK = 0x40                   # Mod4

KEYCODE_BACKSPACE = 22
XK_BackSpace = 0xFF08
XK_Tab = 0xFF09
XK_Return = 0xFF0D
XK_Delete = 0xFFFF
XK_Escape = 0xFF1B
XK_Home = 0xFF50
XK_Left = 0xFF51
XK_Up = 0xFF52
XK_Right = 0xFF53
XK_Down = 0xFF54
XK_Page_Up = 0xFF55
XK_Page_Down = 0xFF56
XK_End = 0xFF57
XK_Insert = 0xFF63
XK_KP_Enter = 0xFF8D

# клавиши-модификаторы: Shift_L/R, Control_L/R, Alt_L/R, Super_L/R,
# Caps_Lock, Num_Lock, ISO_Level3_Shift, Shift_Lock
MODIFIER_KEYCODES = frozenset((
    37, 50, 62, 64, 66, 77, 92, 108, 109, 133, 134,
))

NON_TEXT_KEYS = frozenset((
    XK_Delete, XK_Tab, XK_Escape, XK_Home, XK_Left, XK_Up, XK_Right,
    XK_Down, XK_Page_Up, XK_Page_Down, XK_End, XK_Insert,
))

# Частые двухбуквенные слова, для которых исправление раскладки допустимо.
# Двухбуквенные «слова» слишком шумные: например, «ра» (не слово) при
# перекладывании на en даёт «hf» (гафний), и демон ошибочно переключал бы
# раскладку. Для остальных коротких слов исправление пропускается.
DEFAULT_SHORT_TARGETS = (
    'he', 'in', 'it', 'is', 'at', 'be', 'by', 'do', 'go', 'if', 'me', 'my',
    'no', 'of', 'on', 'or', 'so', 'to', 'up', 'us', 'we', 'an', 'as', 'am',
    'ah', 'oh', 'hi', 'ok', 'lo', 'ex',
    'на', 'не', 'ни', 'но', 'он', 'от', 'из', 'об', 'во', 'ко', 'то', 'уж',
    'ль', 'бы', 'вы', 'мы', 'да', 'же', 'за', 'и', 'к', 'о', 'с', 'у', 'я',
    'а', 'в', 'ё',
)

log = logging.getLogger('layoutfix')


# ---------------------------------------------------------------- X11 через ctypes

class X11Error(RuntimeError):
    pass


class XClassHint(ctypes.Structure):
    _fields_ = [('res_name', ctypes.c_void_p), ('res_class', ctypes.c_void_p)]


class XkbStateRec(ctypes.Structure):
    """Структура из X11/extensions/XKBstr.h (важно точное совпадение размера)."""
    _fields_ = [
        ('group', ctypes.c_ubyte),
        ('locked_group', ctypes.c_ubyte),
        ('base_group', ctypes.c_ushort),
        ('latched_group', ctypes.c_ushort),
        ('mods', ctypes.c_ubyte),
        ('base_mods', ctypes.c_ubyte),
        ('latched_mods', ctypes.c_ubyte),
        ('locked_mods', ctypes.c_ubyte),
        ('compat_state', ctypes.c_ubyte),
        ('grab_mods', ctypes.c_ubyte),
        ('compat_grab_mods', ctypes.c_ubyte),
        ('lookup_mods', ctypes.c_ubyte),
        ('compat_lookup_mods', ctypes.c_ubyte),
        ('ptr_buttons', ctypes.c_ushort),
    ]


def _load_library(names):
    """Загрузить библиотеку по списку имён, с fallback на find_library()."""
    for name in names:
        try:
            return ctypes.CDLL(name)
        except OSError:
            continue
    for name in names:
        base = name.split('.so')[0]
        found = ctypes.util.find_library(base)
        if found:
            try:
                return ctypes.CDLL(found)
            except OSError:
                pass
    raise X11Error('не найдена библиотека: ' + ', '.join(names))


class X11:
    """Тонкая обёртка над libX11/libXtst/libxkbcommon через ctypes."""

    def __init__(self):
        self.lib = _load_library(['libX11.so.6', 'libX11.so'])
        self.xtst = _load_library(['libXtst.so.6', 'libXtst.so'])
        self.xkbcommon = _load_library(['libxkbcommon.so.0', 'libxkbcommon.so'])
        self._declare()

        self.dpy = self.lib.XOpenDisplay(None)
        if not self.dpy:
            raise X11Error('не удалось открыть X-сервер (проверьте DISPLAY)')
        self.use_kde = True        # переключать раскладку через KDE D-Bus, если можно
        self._kde_proxy = None

    def _declare(self):
        lib = self.lib
        lib.XOpenDisplay.restype = ctypes.c_void_p
        lib.XOpenDisplay.argtypes = [ctypes.c_char_p]
        lib.XCloseDisplay.argtypes = [ctypes.c_void_p]
        lib.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.XFlush.argtypes = [ctypes.c_void_p]
        lib.XFree.argtypes = [ctypes.c_void_p]
        lib.XFree.restype = ctypes.c_int
        lib.XInternAtom.restype = ctypes.c_ulong
        lib.XInternAtom.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
        lib.XDisplayKeycodes.argtypes = [ctypes.c_void_p,
                                         ctypes.POINTER(ctypes.c_int),
                                         ctypes.POINTER(ctypes.c_int)]
        lib.XGetKeyboardMapping.restype = ctypes.POINTER(ctypes.c_ulong)
        lib.XGetKeyboardMapping.argtypes = [ctypes.c_void_p, ctypes.c_ubyte,
                                            ctypes.c_int,
                                            ctypes.POINTER(ctypes.c_int)]
        lib.XGetInputFocus.argtypes = [ctypes.c_void_p,
                                       ctypes.POINTER(ctypes.c_ulong),
                                       ctypes.POINTER(ctypes.c_int)]
        lib.XGetInputFocus.restype = ctypes.c_int
        lib.XQueryTree.argtypes = [ctypes.c_void_p, ctypes.c_ulong,
                                   ctypes.POINTER(ctypes.c_ulong),
                                   ctypes.POINTER(ctypes.c_ulong),
                                   ctypes.POINTER(ctypes.POINTER(ctypes.c_ulong)),
                                   ctypes.POINTER(ctypes.c_uint)]
        lib.XQueryTree.restype = ctypes.c_int
        lib.XGetClassHint.argtypes = [ctypes.c_void_p, ctypes.c_ulong,
                                      ctypes.POINTER(XClassHint)]
        lib.XGetClassHint.restype = ctypes.c_int
        lib.XGetWindowProperty.argtypes = [
            ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_long,
            ctypes.c_long, ctypes.c_int, ctypes.c_ulong,
            ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.POINTER(ctypes.c_ubyte)),
        ]
        lib.XGetWindowProperty.restype = ctypes.c_int
        lib.XChangeKeyboardMapping.argtypes = [ctypes.c_void_p, ctypes.c_int,
                                              ctypes.c_int,
                                              ctypes.POINTER(ctypes.c_ulong),
                                              ctypes.c_int]
        lib.XChangeKeyboardMapping.restype = ctypes.c_int
        lib.XkbGetState.argtypes = [ctypes.c_void_p, ctypes.c_uint,
                                    ctypes.POINTER(XkbStateRec)]
        lib.XkbGetState.restype = ctypes.c_int
        lib.XkbLockGroup.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint]
        lib.XkbLockGroup.restype = ctypes.c_int

        self.xtst.XTestFakeKeyEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint,
                                                ctypes.c_int, ctypes.c_ulong]
        self.xtst.XTestFakeKeyEvent.restype = ctypes.c_int
        self.xkbcommon.xkb_keysym_to_utf8.restype = ctypes.c_int
        self.xkbcommon.xkb_keysym_to_utf8.argtypes = [ctypes.c_uint32,
                                                      ctypes.c_char_p,
                                                      ctypes.c_size_t]

    # --- базовые операции -------------------------------------------------

    def close(self):
        try:
            self.lib.XCloseDisplay(self.dpy)
        except Exception:
            pass

    def keysym_to_text(self, keysym):
        """Символ Юникода для keysym (None, если не отображается)."""
        buf = ctypes.create_string_buffer(16)
        n = self.xkbcommon.xkb_keysym_to_utf8(keysym, buf, 16)
        if n <= 0:
            return None
        return buf.value.decode('utf-8', 'replace')

    def get_group_raw(self):
        """«Сырое» значение группы XKB (может быть вне 0..1)."""
        st = XkbStateRec()
        # XkbGetState возвращает Status: 0 (Success) — успех.
        status = self.lib.XkbGetState(self.dpy, XKB_USE_CORE_KBD, ctypes.byref(st))
        if status != 0:
            raise X11Error('XkbGetState завершился ошибкой (status=%d)' % status)
        return int(st.group) & 0xFF

    def get_group(self, num_groups=2):
        """Эффективная группа раскладки (0..num_groups-1).

        XKB хранит «сырое» значение locked_group, которое при переключении
        по Ctrl+Shift может возрастать за пределы числа раскладок
        (0,1,2,3,...), а эффективная группа получается заворачиванием
        по модулю числа групп. Возвращаем именно эффективную группу.
        """
        return self.get_group_raw() % max(1, num_groups)

    def lock_group(self, group):
        """Переключить раскладку.

        В KDE Plasma переключение идёт через org.kde.KeyboardLayouts:
        так индикатор раскладки и память «раскладка на окно» остаются
        в согласованном состоянии (XkbLockGroup их рассинхронизирует).
        Если D-Bus/KDE недоступны — прямой XkbLockGroup.
        """
        if self.use_kde and self._kde_set_layout(group):
            return
        self.lib.XkbLockGroup(self.dpy, XKB_USE_CORE_KBD, group)
        self.lib.XSync(self.dpy, 0)

    def _kde_set_layout(self, index):
        """setLayout(index) в org.kde.KeyboardLayouts; True, если удалось."""
        if self._kde_proxy is None:
            try:
                import gi
                gi.require_version('Gio', '2.0')
                from gi.repository import Gio, GLib
                bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
                self._kde_proxy = Gio.DBusProxy.new_sync(
                    bus, Gio.DBusProxyFlags.NONE, None,
                    b'org.kde.keyboard', b'/Layouts',
                    b'org.kde.KeyboardLayouts', None)
            except Exception:
                self._kde_proxy = False
        if self._kde_proxy is False:
            return False
        try:
            from gi.repository import Gio, GLib
            self._kde_proxy.call_sync(
                'setLayout', GLib.Variant('(u)', (index,)),
                Gio.DBusCallFlags.NONE, 500, None)
            return True
        except Exception:
            return False

    def tap_keys(self, sequence):
        """Нажать последовательность [(keycode, shift)] через XTest.

        Используются настоящие keycode: метод ввода (IBus и т.п.) получает
        обычные события клавиатуры и корректно преобразует их в символы.
        Возвращает список keycode нажатий — по нему движок отбрасывает
        собственные события из потока XRecord.
        """
        pressed = []
        for keycode, shift in sequence:
            if shift:
                self.xtst.XTestFakeKeyEvent(self.dpy, 50, 1, 0)   # Shift_L
                pressed.append(50)
            self.xtst.XTestFakeKeyEvent(self.dpy, keycode, 1, 0)
            pressed.append(keycode)
            self.xtst.XTestFakeKeyEvent(self.dpy, keycode, 0, 0)
            if shift:
                self.xtst.XTestFakeKeyEvent(self.dpy, 50, 0, 0)
        self.lib.XSync(self.dpy, 0)
        return pressed

    # --- фокус и свойства окна -------------------------------------------

    def focus_window(self):
        win = ctypes.c_ulong()
        revert = ctypes.c_int()
        if not self.lib.XGetInputFocus(self.dpy, ctypes.byref(win), ctypes.byref(revert)):
            raise X11Error('XGetInputFocus завершился ошибкой')
        return int(win.value)

    def _window_ancestors(self, win, limit=8):
        cur = win
        for _ in range(limit):
            yield cur
            root = ctypes.c_ulong()
            parent = ctypes.c_ulong()
            children = ctypes.POINTER(ctypes.c_ulong)()
            nchildren = ctypes.c_uint()
            if not self.lib.XQueryTree(self.dpy, cur, ctypes.byref(root),
                                       ctypes.byref(parent),
                                       ctypes.byref(children),
                                       ctypes.byref(nchildren)):
                return
            if children:
                self.lib.XFree(children)
            if parent.value in (0, root.value):
                return
            cur = int(parent.value)

    def _prop_u32(self, win, name):
        atom = self.lib.XInternAtom(self.dpy, name, 0)
        actual_type = ctypes.c_ulong()
        fmt = ctypes.c_int()
        nitems = ctypes.c_ulong()
        bytes_after = ctypes.c_ulong()
        prop = ctypes.POINTER(ctypes.c_ubyte)()
        status = self.lib.XGetWindowProperty(
            self.dpy, win, atom, 0, 1, 0, 0,
            ctypes.byref(actual_type), ctypes.byref(fmt), ctypes.byref(nitems),
            ctypes.byref(bytes_after), ctypes.byref(prop))
        value = None
        if status == 0 and nitems.value >= 1:
            value = int(ctypes.cast(prop, ctypes.POINTER(ctypes.c_ulong))[0])
        if prop:
            self.lib.XFree(prop)
        return value

    def _prop_text(self, win, name):
        atom = self.lib.XInternAtom(self.dpy, name, 0)
        actual_type = ctypes.c_ulong()
        fmt = ctypes.c_int()
        nitems = ctypes.c_ulong()
        bytes_after = ctypes.c_ulong()
        prop = ctypes.POINTER(ctypes.c_ubyte)()
        status = self.lib.XGetWindowProperty(
            self.dpy, win, atom, 0, 4096, 0, 0,
            ctypes.byref(actual_type), ctypes.byref(fmt), ctypes.byref(nitems),
            ctypes.byref(bytes_after), ctypes.byref(prop))
        text = None
        if status == 0 and nitems.value > 0:
            raw = ctypes.string_at(prop, nitems.value)
            try:
                text = raw.decode('utf-8')
            except UnicodeDecodeError:
                text = raw.decode('latin-1', 'replace')
        if prop:
            self.lib.XFree(prop)
        return text

    def _class_hint(self, win):
        hint = XClassHint()
        if not self.lib.XGetClassHint(self.dpy, win, ctypes.byref(hint)):
            return None
        result = {}
        for field in ('res_name', 'res_class'):
            ptr = getattr(hint, field)
            if ptr:
                result[field] = ctypes.cast(ptr, ctypes.c_char_p).value.decode(
                    'utf-8', 'replace')
            else:
                result[field] = None
            self.lib.XFree(ptr)
        return result

    def focus_info(self):
        """PID, класс и заголовок окна в фокусе."""
        win = self.focus_window()
        pid = None
        klass = None
        title = None
        for w in self._window_ancestors(win):
            if pid is None:
                pid = self._prop_u32(w, b'_NET_WM_PID')
            if klass is None:
                hint = self._class_hint(w)
                if hint:
                    klass = hint.get('res_class') or hint.get('res_name')
            if title is None:
                title = self._prop_text(w, b'_NET_WM_NAME') or self._prop_text(w, b'WM_NAME')
            if pid is not None and klass is not None and title is not None:
                break
        return {'window': win, 'pid': pid, 'class': klass, 'title': title}


# ---------------------------------------------------------------- карта клавиш

class Keymap:
    """Таблица keycode -> keysym для двух групп (раскладок)."""

    def __init__(self, x11, log_):
        self.x11 = x11
        self.log = log_
        self.min_kc = 0
        self.max_kc = 0
        self.ksk = 0
        self.syms = []
        self.refresh()

    def refresh(self):
        lib = self.x11.lib
        dpy = self.x11.dpy
        mn = ctypes.c_int()
        mx = ctypes.c_int()
        lib.XDisplayKeycodes(dpy, ctypes.byref(mn), ctypes.byref(mx))
        self.min_kc = mn.value
        self.max_kc = mx.value

        ksk = ctypes.c_int()
        ptr = lib.XGetKeyboardMapping(dpy, self.min_kc, 1, ctypes.byref(ksk))
        if not ptr:
            raise X11Error('XGetKeyboardMapping вернул NULL')
        lib.XFree(ptr)
        self.ksk = ksk.value
        if self.ksk < 4:
            self.log.warning('В раскладке меньше двух групп (keysyms_per_keycode=%d) — '
                             'исправление невозможно', self.ksk)

        count = self.max_kc - self.min_kc + 1
        ptr = lib.XGetKeyboardMapping(dpy, self.min_kc, count, ctypes.byref(ksk))
        if not ptr:
            raise X11Error('XGetKeyboardMapping вернул NULL')
        total = count * self.ksk
        arr = ctypes.cast(ptr, ctypes.POINTER(ctypes.c_ulong * total)).contents
        self.syms = [int(v) for v in arr]
        lib.XFree(ptr)

    def keysym(self, keycode, group, level):
        idx = group * 2 + level
        if idx >= self.ksk:
            return 0
        pos = (keycode - self.min_kc) * self.ksk + idx
        if 0 <= pos < len(self.syms):
            return self.syms[pos]
        return 0

    def find_keysym(self, keysym, group):
        """Найти (keycode, level), дающий символ в указанной раскладке."""
        for keycode in range(self.min_kc, self.max_kc + 1):
            for level in (0, 1):
                if self.keysym(keycode, group, level) == keysym:
                    return keycode, level
        return None


# ---------------------------------------------------------------- словари

class Dictionary:
    """Hunspell: libhunspell через ctypes,Fallback — CLI hunspell."""

    HUNSPELL_LIBS = ('libhunspell-1.7.so.0', 'libhunspell-1.7.so',
                     'libhunspell-1.6.so.0', 'libhunspell-1.6.so',
                     'libhunspell.so.0', 'libhunspell.so')

    def __init__(self, dict_dir, name, log_):
        self.name = name
        self.dir = dict_dir
        self.log = log_
        self.aff = os.path.join(dict_dir, name + '.aff')
        self.dic = os.path.join(dict_dir, name + '.dic')
        self.lib = None
        self.handle = None
        if not (os.path.isfile(self.aff) and os.path.isfile(self.dic)):
            raise X11Error('словарь %s не найден в %s' % (name, dict_dir))
        for soname in self.HUNSPELL_LIBS:
            try:
                lib = ctypes.CDLL(soname)
            except OSError:
                continue
            try:
                lib.Hunspell_create.restype = ctypes.c_void_p
                lib.Hunspell_create.argtypes = [ctypes.c_char_p, ctypes.c_char_p]
                lib.Hunspell_spell.restype = ctypes.c_int
                lib.Hunspell_spell.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
                handle = lib.Hunspell_create(self.aff.encode('utf-8'),
                                             self.dic.encode('utf-8'))
            except AttributeError:
                continue
            if handle:
                self.lib = lib
                self.handle = handle
                return
        self.log.warning('libhunspell не найдена, используется CLI hunspell '
                         '(медленнее) для словаря %s', name)

    def valid(self, word):
        if self.handle:
            return self.lib.Hunspell_spell(self.handle, word.encode('utf-8')) == 1
        return self._cli_valid(word)

    def _cli_valid(self, word):
        env = dict(os.environ)
        env['DICPATH'] = self.dir
        try:
            proc = subprocess.run(
                ['hunspell', '-l', '-d', self.name],
                input=word.encode('utf-8'), stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, env=env, timeout=3)
        except Exception:
            return False
        return proc.stdout.strip() == b''


# ---------------------------------------------------------------- AT-SPI / фокус

class FocusTracker:
    """Отслеживание роли виджета в фокусе через AT-SPI.

    Все вызовы Atspi выполняются в отдельном потоке (GLib MainLoop).
    Обработчик XRecord читает только готовое значение роли, поэтому
    дорогие обходы дерева не тормозят печать и не конфликтуют по потокам.
    """

    def __init__(self, log_):
        self.log = log_
        self.enabled = False
        self.lock = threading.Condition()
        self.role = None
        self.role_pid = None
        self._request = None       # (pid, title) — нужно найти роль
        self._resolved = True      # последний запрос обработан
        self.Atspi = None
        try:
            import gi
            gi.require_version('Atspi', '2.0')
            from gi.repository import Atspi, GLib
        except Exception as exc:
            self.log.warning('AT-SPI недоступен, поля паролей не определяются: %s', exc)
            return
        self.Atspi = Atspi
        self.GLib = GLib
        self.thread = threading.Thread(target=self._run, daemon=True,
                                       name='layoutfix-atspi')
        self.thread.start()
        self.enabled = True

    # -- поток AT-SPI ------------------------------------------------------

    def _run(self):
        try:
            listener = self.Atspi.EventListener.new(self._on_focus_event, None)
            listener.register('object:state-changed:focused')
            loop = self.GLib.MainLoop()
            self.GLib.timeout_add(120, self._on_tick)
            loop.run()
        except Exception as exc:
            self.log.warning('поток AT-SPI остановлен: %s', exc)
            with self.lock:
                self.role = None
                self.role_pid = None
                self.enabled = False

    def _on_focus_event(self, event, user_data):
        try:
            role = event.source.get_role().value_nick
            pid = event.source.get_process_id()
        except Exception:
            return
        with self.lock:
            self.role = role
            self.role_pid = int(pid) if pid else 0

    def _on_tick(self):
        with self.lock:
            request = self._request
            self._request = None
        if request is not None:
            role = self._walk_role(*request)
            with self.lock:
                self.role = role
                self.role_pid = request[0] if role is not None else None
                self._resolved = True
                self.lock.notify_all()
        return True

    # -- интерфейс для движка ---------------------------------------------

    def current_role(self, pid, title=None, timeout=0.3):
        """Роль виджета в фокусе или None, если не определена."""
        with self.lock:
            if pid and self.role_pid == pid:
                return self.role
            self._request = (pid, title)
            self._resolved = False
            deadline = time.monotonic() + timeout
            while not self._resolved and time.monotonic() < deadline:
                self.lock.wait(0.01)
            if pid and self.role_pid == pid:
                return self.role
        return None

    # -- обход дерева ------------------------------------------------------

    def _walk_role(self, pid, title):
        try:
            desktop = self.Atspi.get_desktop(0)
            apps = [desktop.get_child_at_index(i)
                    for i in range(desktop.get_child_count())]
        except Exception:
            return None
        candidates = []
        for app in apps:
            try:
                if pid and app.get_process_id() == pid:
                    candidates.append(app)
            except Exception:
                pass
        if not candidates and title:
            for app in apps:
                try:
                    for i in range(app.get_child_count()):
                        window = app.get_child_at_index(i)
                        if window is not None and window.get_name() == title:
                            candidates.append(app)
                            break
                except Exception:
                    pass
        for app in candidates:
            node = self._find_focused(app)
            if node is not None:
                try:
                    return node.get_role().value_nick
                except Exception:
                    return None
        return None

    def _find_focused(self, root):
        deadline = time.monotonic() + WALK_TIMEOUT
        budget = [MAX_NODES_PER_WALK]

        def walk(node, depth):
            if budget[0] <= 0 or time.monotonic() > deadline:
                return None
            budget[0] -= 1
            try:
                if node.get_state_set().contains(self.Atspi.StateType.FOCUSED):
                    return node
            except Exception:
                pass
            if depth >= 30:
                return None
            try:
                count = node.get_child_count()
            except Exception:
                return None
            for i in range(count):
                try:
                    child = node.get_child_at_index(i)
                except Exception:
                    continue
                if child is None:
                    continue
                found = walk(child, depth + 1)
                if found is not None:
                    return found
            return None

        return walk(root, 0)


class PasswordGuard:
    """Не даёт исправлять текст в полях паролей и терминалах."""

    def __init__(self, cfg, x11, tracker, log_):
        self.x11 = x11
        self.tracker = tracker
        self.log = log_
        self.deny_roles = set(cfg.getlist('password', 'atspi_roles',
                                          ['password-text', 'terminal']))
        self.deny_class_res = []
        for pattern in cfg.getlist('password', 'window_class_denylist', []):
            try:
                self.deny_class_res.append(re.compile(pattern, re.IGNORECASE))
            except re.error as exc:
                self.log.warning('неверное регулярное выражение в '
                                 'window_class_denylist: %r (%s)', pattern, exc)
        # Приложения без AT-SPI (некоторые Electron/Chromium-приложения),
        # в которых тем не менее можно исправлять текст.
        self.trusted_class_res = []
        for pattern in cfg.getlist('password', 'trusted_window_classes', []):
            try:
                self.trusted_class_res.append(re.compile(pattern, re.IGNORECASE))
            except re.error as exc:
                self.log.warning('неверное регулярное выражение в '
                                 'trusted_window_classes: %r (%s)', pattern, exc)
        # Приложения, в которых демон не делает ничего: их ввод (например,
        # виртуальная машина VirtualBox) трогать нельзя.
        self.ignore_class_res = []
        for pattern in cfg.getlist('password', 'ignore_window_classes',
                                   ['virtualbox']):
            try:
                self.ignore_class_res.append(re.compile(pattern, re.IGNORECASE))
            except re.error as exc:
                self.log.warning('неверное регулярное выражение в '
                                 'ignore_window_classes: %r (%s)', pattern, exc)
        self.unknown_policy = cfg.get('password', 'unknown_focus_policy',
                                      'skip').strip().lower()
        if self.unknown_policy not in ('skip', 'allow'):
            self.log.warning('неизвестное значение unknown_focus_policy=%r, '
                             'используется skip', self.unknown_policy)
            self.unknown_policy = 'skip'

    def check(self):
        """Вернуть None, если исправлять можно, иначе причину запрета."""
        info = self.x11.focus_info()
        klass = (info.get('class') or '').lower()
        for pattern in self.ignore_class_res:
            if pattern.search(klass):
                return 'окно %r в списке игнорируемых' % klass
        for pattern in self.deny_class_res:
            if pattern.search(klass):
                return 'окно %r в списке чувствительных' % klass
        if any(pattern.search(klass) for pattern in self.trusted_class_res):
            # Приложение в списке доверенных: поле ввода не определить
            # (нет AT-SPI), но пользователь разрешил исправление.
            return None
        if not self.tracker.enabled:
            return ('AT-SPI недоступен (unknown_focus_policy=%s)'
                    % self.unknown_policy) if self.unknown_policy == 'skip' else None
        role = self.tracker.current_role(info.get('pid'), info.get('title'))
        if role is None:
            return ('поле ввода не определено (unknown_focus_policy=%s)'
                    % self.unknown_policy) if self.unknown_policy == 'skip' else None
        if role in self.deny_roles or role.startswith('password'):
            return 'поле ввода с ролью %r' % role
        return None


# ---------------------------------------------------------------- движок

class Engine:
    """Анализ введённого слова и исправление раскладки."""

    EXPECTED_TTL = 1.0   # сек — сколько ждать собственное событие из XTest

    def __init__(self, cfg, x11, keymap, dicts, guard, layouts, display):
        self.cfg = cfg
        self.x11 = x11
        self.keymap = keymap
        self.dicts = dicts
        self.guard = guard
        self.layouts = layouts
        self.display = display          # python-xlib Display (для select)
        self.chunk = []                 # [(keycode, level, shift), ...]
        self.expected = []             # [(keycode, deadline)] — свои нажатия
        self.pending_delimiter = None  # (keycode, shift, is_enter)
        self._keymap_refreshed = time.monotonic()
        # Если «сырая» группа XKB вышла за пределы числа раскладок
        # (так бывает после нескольких Ctrl+Shift), приведём её к
        # эффективной — иначе приложения могут показывать неверный индикатор.
        try:
            raw = self.x11.get_group_raw()
            if raw >= len(layouts):
                self.x11.lock_group(raw % len(layouts))
        except Exception:
            pass
        self.min_len = cfg.getint('general', 'min_word_length', 2)
        self.max_len = cfg.getint('general', 'max_word_length', 32)
        self.fix_word = cfg.getbool('general', 'fix_word', True)
        self.fix_on_enter = cfg.getbool('general', 'fix_on_enter', False)
        self.switch_on_enter = cfg.getbool('general', 'switch_on_enter', True)
        self.inject_delay = cfg.getfloat('general', 'inject_delay', 0.05)
        self.short_targets = set(
            w.strip().lower()
            for w in cfg.getlist('general', 'short_target_words',
                                 DEFAULT_SHORT_TARGETS))

    # -- обработка событий ------------------------------------------------

    def on_key_press(self, keycode, state):
        # «Сырая» группа XKB после нескольких Ctrl+Shift может выйти за
        # пределы числа раскладок (0..3 при двух раскладках). Эффективная
        # раскладка при этом верна, но индикатор KDE показывает неверную
        # раскладку. Приводим «сырое» значение к эффективной группе.
        raw = self.x11.get_group_raw()
        if raw >= len(self.layouts):
            self.x11.lock_group(raw % len(self.layouts))
        now = time.monotonic()
        if now - self._keymap_refreshed > 60:
            self._keymap_refreshed = now
            try:
                self.keymap.refresh()
            except Exception as exc:
                log.debug('не удалось обновить карту клавиш: %s', exc)
        # отбрасываем собственные XTest-нажатия (по порядку и времени)
        while self.expected and self.expected[0][1] < now:
            self.expected.pop(0)
        if self.expected and self.expected[0][0] == keycode:
            self.expected.pop(0)
            return
        if state & (CONTROL_MASK | ALT_MASK | SUPER_MASK):
            self.chunk = []
            return
        if keycode in MODIFIER_KEYCODES:
            return

        # Для классификации клавиши (буква/не буква) группа не важна,
        # поэтому на каждое нажатие X-запрос не делается.
        shift = bool(state & SHIFT_MASK)
        level = 1 if shift else 0
        keysym = self.keymap.keysym(keycode, 0, level)
        if keysym == 0:
            self.chunk = []
            return
        if state & LOCK_MASK and self._is_letter_key(keycode, level):
            level ^= 1

        if keysym == XK_BackSpace:
            if self.chunk:
                self.chunk.pop()
            return
        if keysym in NON_TEXT_KEYS:
            self.chunk = []
            return
        if keysym in (XK_Return, XK_KP_Enter):
            self.pending_delimiter = (keycode, level, True, self.chunk)
            self.chunk = []
            return

        # Буквой считаем клавишу, если она даёт букву хотя бы в одной
        # раскладке: например, клавиша «[» в английской раскладке — это
        # «[», но в русской — буква «х», и слово «происходит»,
        # набранное в английской раскладке, содержит её.
        if self._is_letter_key(keycode, level):
            self.chunk.append((keycode, level, shift))
            return

        # разделитель: ждём отпускания клавиши — к этому моменту в очереди
        # XRecord не останется её же release, и проверка «пользователь
        # печатает дальше» не будет ложно срабатывать
        self.pending_delimiter = (keycode, level, False, self.chunk)
        self.chunk = []

    def on_key_release(self, keycode):
        if self.pending_delimiter and keycode == self.pending_delimiter[0]:
            delimiter_keycode, delimiter_level, is_enter, chunk = self.pending_delimiter
            self.pending_delimiter = None
            self._flush(chunk, delimiter_keycode, delimiter_level, is_enter)

    def on_click(self):
        self.chunk = []

    @staticmethod
    def _is_letter(keysym):
        return (0x61 <= keysym <= 0x7A) or (0x41 <= keysym <= 0x5A) or \
               (0x06C0 <= keysym <= 0x06FF)

    def _is_letter_key(self, keycode, level):
        """Клавиша даёт букву хотя бы в одной раскладке."""
        for group in (0, 1):
            if self._is_letter(self.keymap.keysym(keycode, group, level)):
                return True
        return False

    # -- анализ и исправление ---------------------------------------------

    def _flush(self, chunk, delimiter_keycode, delimiter_level, is_enter):
        group = self.x11.get_group(len(self.layouts))
        other = (group + 1) % len(self.layouts)
        dict_current = self.dicts.get(self.layouts[group])
        dict_other = self.dicts.get(self.layouts[other])
        if dict_current is None or dict_other is None:
            return

        delimiter_keysym = self.keymap.keysym(delimiter_keycode, group,
                                             delimiter_level)
        if not delimiter_keysym:
            return

        # Хвостовые клавиши, которые в текущей раскладке не буквы — это
        # знаки препинания (например, «ghbdtn,»). В слово они не входят,
        # но их нужно перепечатать после исправления.
        tail = []
        while chunk and not self._is_letter(
                self.keymap.keysym(chunk[-1][0], group, chunk[-1][1])):
            tail.insert(0, chunk.pop())

        if len(chunk) < self.min_len or len(chunk) > self.max_len:
            return

        typed_keysyms = [self.keymap.keysym(kc, group, lv) for kc, lv, _ in chunk]
        if not all(typed_keysyms):
            return
        typed = ''.join(self.x11.keysym_to_text(k) or '' for k in typed_keysyms)
        if len(typed) != len(chunk):
            return
        if dict_current.valid(typed):
            return

        other_keysyms = [self.keymap.keysym(kc, other, lv) for kc, lv, _ in chunk]
        if not all(other_keysyms):
            return
        other_word = ''.join(self.x11.keysym_to_text(k) or ''
                             for k in other_keysyms)
        if len(other_word) != len(chunk) or not other_word.isalpha():
            return
        if other_word == typed or not dict_other.valid(other_word):
            return
        if len(other_word) < 3 and other_word.lower() not in self.short_targets:
            # слишком короткое и нечастое слово — велик риск ложного срабатывания
            log.debug('пропуск: короткое слово %r не в списке частых', other_word)
            return

        reason = self.guard.check()
        if reason:
            log.info('пропуск (%s): %r -> %r', reason, typed, other_word)
            return
        if self._pending_input():
            log.debug('пропуск: пользователь продолжает печатать')
            return

        if is_enter:
            if self.fix_on_enter and self.fix_word:
                self._fix(other, chunk, tail, delimiter_keysym,
                          typed, other_word)
            elif self.switch_on_enter:
                self.x11.lock_group(other)
                log.info('раскладка переключена (enter): %r -> %r',
                         typed, other_word)
            return

        if not self.fix_word:
            self.x11.lock_group(other)
            log.info('раскладка переключена: %r -> %r', typed, other_word)
            return
        self._fix(other, chunk, tail, delimiter_keysym, typed, other_word)

    def _fix(self, group, chunk, tail, delimiter_keysym, typed, other_word):
        # Знаки препинания и разделитель перепечатываются по символам:
        # в другой раскладке те же клавиши дают другие символы
        # (например, «,» в русской раскладке — это «б»).
        extras = []
        for keysym in [self.keymap.keysym(kc, self.x11.get_group(len(self.layouts)), lv)
                       for kc, lv, _ in tail] + [delimiter_keysym]:
            position = self.keymap.find_keysym(keysym, group)
            if position is None:
                log.debug('пропуск: символ %r не найден в раскладке %d',
                          keysym, group)
                return
            extras.append((position[0], position[1] == 1))

        self.x11.lock_group(group)
        # Методы ввода (IBus) обновляют группу XKB асинхронно: без паузы
        # первый символ после переключения может уйти в старой раскладке.
        time.sleep(self.inject_delay)
        # BackSpace стирает разделитель, слово и хвостовые знаки, затем
        # печатается исправленное слово, знаки и разделитель.
        sequence = [(KEYCODE_BACKSPACE, False)] * (len(chunk) + len(tail) + 1)
        sequence.extend((keycode, shift) for keycode, _level, shift in chunk)
        sequence.extend(extras)
        if self.x11.get_group() != group:
            # раскладку успели поменять извне — вернуть нужную
            self.x11.lock_group(group)
        self.expected.extend(
            (kc, time.monotonic() + self.EXPECTED_TTL)
            for kc in self.x11.tap_keys(sequence))
        log.info('исправлено: %r -> %r', typed, other_word)

    def _pending_input(self):
        """Пользователь уже печатает дальше — исправлять опасно."""
        try:
            ready, _, _ = select.select([self.display.fileno()], [], [], 0)
            return bool(ready)
        except Exception:
            return False


# ---------------------------------------------------------------- записывающий поток

class Recorder:
    """XRecord-цикл: перехват клавиш и передача их движку."""

    def __init__(self, engine, log_):
        self.engine = engine
        self.log = log_
        self.display = None
        self.context = None

    def run(self):
        self.display = xlib_display.Display()
        if not self.display.has_extension('RECORD'):
            raise X11Error('расширение RECORD не поддерживается X-сервером')
        range8 = lambda first, last: {'first': first, 'last': last}
        ext_range = {'major_range_first': 0, 'major_range_last': 0,
                     'minor_range_first': 0, 'minor_range_last': 0}
        record_range = {
            'core_requests': range8(0, 0), 'core_replies': range8(0, 0),
            'ext_requests': ext_range, 'ext_replies': ext_range,
            'delivered_events': range8(0, 0),
            # 2..3 — KeyPress/KeyRelease, 4..5 — ButtonPress/ButtonRelease
            'device_events': range8(2, 5),
            'errors': range8(0, 0),
            'client_started': False, 'client_died': False,
        }
        self.context = self.display.record_create_context(
            0, [record.AllClients], [record_range])
        self.engine.display = self.display
        self.log.info('запущен, раскладки: %s', ', '.join(self.engine.layouts))
        # Вызов блокируется до конца работы демона; события обрабатываются
        # в _on_reply по мере поступления.
        self.display.record_enable_context(self.context, self._on_reply)
        self.log.info('XRecord-цикл завершён')

    def _on_reply(self, reply):
        if reply.category != record.FromServer:
            return
        data = reply.data
        if len(data) != 32:
            return
        event_type = data[0]
        if event_type == 2:      # KeyPress
            state = int.from_bytes(data[28:32], 'little')
            self.engine.on_key_press(data[1], state)
        elif event_type == 3:    # KeyRelease
            self.engine.on_key_release(data[1])
        elif event_type == 4:    # ButtonPress
            self.engine.on_click()

    def close(self):
        try:
            if self.context is not None:
                self.display.record_disable_context(self.context)
                self.display.record_free_context(self.context)
        except Exception:
            pass
        try:
            if self.display is not None:
                self.display.close()
        except Exception:
            pass


# ---------------------------------------------------------------- конфигурация

class Config:
    """Чтение INI-конфига с разумными значениями по умолчанию."""

    def __init__(self, path):
        self.parser = configparser.ConfigParser()
        self.parser.read_dict({
            'general': {
                'min_word_length': '2',
                'max_word_length': '32',
                'fix_word': 'true',
                'fix_on_enter': 'false',
                'switch_on_enter': 'true',
                'log_file': '~/.cache/layoutfix.log',
                'log_level': 'INFO',
                'inject_delay': '0.05',
                'short_target_words': '',
            },
            'layouts': {
                'layouts': '',
                'dicts': 'us:en_US,ru:ru_RU',
                'dict_dir': '',
            },
            'password': {
                'atspi_roles': 'password-text,terminal',
                'window_class_denylist': '',
                'trusted_window_classes': '',
                'ignore_window_classes': 'virtualbox',
                'unknown_focus_policy': 'skip',
            },
        })
        self.path = path
        if path and os.path.isfile(path):
            self.parser.read(path, encoding='utf-8')

    def get(self, section, option, fallback=None):
        try:
            return self.parser.get(section, option, fallback=fallback)
        except (configparser.Error, ValueError):
            return fallback

    def getint(self, section, option, fallback=0):
        try:
            return self.parser.getint(section, option, fallback=fallback)
        except (configparser.Error, ValueError):
            return fallback

    def getfloat(self, section, option, fallback=0.0):
        try:
            return self.parser.getfloat(section, option, fallback=fallback)
        except (configparser.Error, ValueError):
            return fallback

    def getbool(self, section, option, fallback=False):
        try:
            return self.parser.getboolean(section, option, fallback=fallback)
        except (configparser.Error, ValueError):
            return fallback

    def getlist(self, section, option, fallback=()):
        raw = self.get(section, option, '')
        if raw is None or raw == '':
            return list(fallback)
        return [item.strip() for item in raw.split(',') if item.strip()]


def detect_layouts():
    """Список раскладок из setxkbmap -query (us,ru -> ['us', 'ru'])."""
    try:
        proc = subprocess.run(['setxkbmap', '-query'], stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, timeout=3)
        for line in proc.stdout.decode('utf-8', 'replace').splitlines():
            line = line.strip()
            if line.startswith('layout:'):
                value = line.split(':', 1)[1].strip()
                return [item.strip() for item in value.split(',') if item.strip()]
    except Exception:
        pass
    return []


# ---------------------------------------------------------------- точка входа

def setup_logging(path, level):
    root = logging.getLogger()
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    formatter = logging.Formatter('%(asctime)s %(levelname)s %(message)s')
    handlers = [logging.StreamHandler(sys.stderr)]
    if path:
        path = os.path.expanduser(path)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        handlers.append(logging.FileHandler(path, encoding='utf-8'))
    for handler in handlers:
        handler.setFormatter(formatter)
        root.addHandler(handler)


def build_engine(cfg):
    x11 = X11()
    x11.use_kde = cfg.getbool('general', 'use_kde_layout_api', True)
    keymap = Keymap(x11, log)

    dict_dir = cfg.get('layouts', 'dict_dir') or os.path.join(HERE, 'dicts')
    dict_dir = os.path.expanduser(dict_dir)
    mapping = {}
    for item in cfg.getlist('layouts', 'dicts', []):
        if ':' in item:
            layout, name = item.split(':', 1)
            mapping[layout.strip()] = name.strip()
    layouts = cfg.getlist('layouts', 'layouts', [])
    if not layouts:
        layouts = detect_layouts()
    if not layouts:
        layouts = list(mapping)
    if len(layouts) < 2:
        raise X11Error('нужно не меньше двух раскладок (сейчас: %s)' % layouts)
    layouts = layouts[:2]

    dicts = {}
    for index, layout in enumerate(layouts):
        name = mapping.get(layout)
        if not name:
            log.warning('для раскладки %s не задан словарь', layout)
            continue
        try:
            dicts[layout] = Dictionary(dict_dir, name, log)
            log.info('словарь %s (%s) загружен', name, layout)
        except Exception as exc:
            log.warning('словарь %s не загружен: %s', name, exc)

    tracker = FocusTracker(log)
    guard = PasswordGuard(cfg, x11, tracker, log)
    return x11, keymap, dicts, guard, layouts, tracker


def main(argv=None):
    parser = argparse.ArgumentParser(
        description='Автоматическое переключение раскладки (X11).')
    parser.add_argument('-c', '--config', default=None,
                        help='путь к конфигу (по умолчанию '
                             '~/.config/layoutfix/config.ini)')
    parser.add_argument('--check', action='store_true',
                        help='проверить окружение и выйти')
    parser.add_argument('--stop', action='store_true',
                        help='остановить запущенный демон и выйти')
    args = parser.parse_args(argv)

    config_path = args.config or os.path.join(
        os.environ.get('XDG_CONFIG_HOME', os.path.expanduser('~/.config')),
        'layoutfix', 'config.ini')
    cfg = Config(config_path)
    setup_logging(cfg.get('general', 'log_file'), cfg.get('general', 'log_level', 'INFO'))

    if args.check:
        return check_environment(cfg)
    if args.stop:
        return stop_daemon(cfg)

    try:
        x11, keymap, dicts, guard, layouts, tracker = build_engine(cfg)
    except X11Error as exc:
        log.error('%s', exc)
        return 1

    if not dicts:
        log.error('не загружено ни одного словаря')
        return 1

    pidfile = os.path.expanduser(cfg.get('general', 'pidfile', '~/.cache/layoutfix.pid'))
    # защита от повторного запуска: два демона будут исправлять одно и то же
    if os.path.exists(pidfile):
        try:
            with open(pidfile, encoding='utf-8') as fh:
                other_pid = int(fh.read().strip())
            os.kill(other_pid, 0)
            log.error('уже запущен экземпляр с pid %d (pid-файл %s)',
                      other_pid, pidfile)
            return 1
        except (OSError, ValueError):
            pass
    try:
        os.makedirs(os.path.dirname(pidfile), exist_ok=True)
        with open(pidfile, 'w', encoding='utf-8') as fh:
            fh.write(str(os.getpid()))
    except OSError:
        log.warning('не удалось записать pid-файл %s', pidfile)

    engine = Engine(cfg, x11, keymap, dicts, guard, layouts, None)
    recorder = Recorder(engine, log)

    def stop(signum, frame):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    try:
        recorder.run()
    except SystemExit:
        pass
    except Exception as exc:
        log.exception('демон остановлен из-за ошибки: %s', exc)
        return 1
    finally:
        recorder.close()
        try:
            os.unlink(pidfile)
        except OSError:
            pass
        x11.close()
    return 0


def _alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def stop_daemon(cfg):
    """Остановить демон по pid-файлу (для ярлыка на рабочем столе)."""
    pidfile = os.path.expanduser(cfg.get('general', 'pidfile',
                                         '~/.cache/layoutfix.pid'))
    if not os.path.exists(pidfile):
        print('демон не запущен')
        return 0
    try:
        with open(pidfile, encoding='utf-8') as fh:
            pid = int(fh.read().strip())
    except (OSError, ValueError):
        print('повреждённый pid-файл: %s' % pidfile)
        return 1
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        try:
            os.unlink(pidfile)
        except OSError:
            pass
        print('демон не запущен (устаревший pid-файл)')
        return 0
    except PermissionError:
        print('нет прав остановить процесс %d' % pid)
        return 1
    for _ in range(50):
        if not _alive(pid):
            break
        time.sleep(0.1)
    else:
        print('демон не завершился за 5 с')
        return 1
    print('демон остановлен')
    return 0


def check_environment(cfg):
    """Диагностика: библиотеки, DISPLAY, словари, AT-SPI, RECORD."""
    ok = True

    def report(title, good, detail=''):
        nonlocal ok
        print('[%s] %s%s' % ('+' if good else '!', title,
                             ': ' + detail if detail else ''))
        ok = ok and good

    report('DISPLAY', bool(os.environ.get('DISPLAY')), os.environ.get('DISPLAY', ''))
    for libname in ('libX11.so.6', 'libXtst.so.6', 'libxkbcommon.so.0'):
        try:
            ctypes.CDLL(libname)
            report(libname, True)
        except OSError:
            report(libname, False, 'не найдена')

    try:
        x11 = X11()
        report('X-сервер', True)
        try:
            keymap = Keymap(x11, log)
            report('карта клавиш', True,
                   'keysyms_per_keycode=%d' % keymap.ksk)
        except Exception as exc:
            report('карта клавиш', False, str(exc))
        try:
            group = x11.get_group()
            report('XKB', True, 'текущая группа=%d' % group)
        except Exception as exc:
            report('XKB', False, str(exc))
    except Exception as exc:
        report('X-сервер', False, str(exc))

    layouts = cfg.getlist('layouts', 'layouts', []) or detect_layouts()
    report('раскладки', bool(layouts), ','.join(layouts) or 'не определены')

    dict_dir = os.path.expanduser(cfg.get('layouts', 'dict_dir') or
                                  os.path.join(HERE, 'dicts'))
    for item in cfg.getlist('layouts', 'dicts', []):
        if ':' not in item:
            continue
        layout, name = item.split(':', 1)
        aff = os.path.join(dict_dir, name.strip() + '.aff')
        dic = os.path.join(dict_dir, name.strip() + '.dic')
        report('словарь %s' % name.strip(),
               os.path.isfile(aff) and os.path.isfile(dic),
               'файлы %s' % dict_dir if os.path.isfile(aff) else 'не найден')

    try:
        import gi
        gi.require_version('Atspi', '2.0')
        from gi.repository import Atspi
        Atspi.get_desktop(0)
        report('AT-SPI', True)
    except Exception as exc:
        report('AT-SPI', False, str(exc))

    try:
        d = xlib_display.Display()
        has_record = d.has_extension('RECORD')
        d.close()
        report('RECORD', has_record)
    except Exception as exc:
        report('RECORD', False, str(exc))

    print('Итог: %s' % ('всё в порядке' if ok else 'есть проблемы'))
    return 0 if ok else 1


if __name__ == '__main__':
    raise SystemExit(main())
