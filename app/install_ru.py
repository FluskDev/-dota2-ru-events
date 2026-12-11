# -*- coding: utf-8 -*-
"""Русская локализация ивента Dota 2 «Балаган безумия».

Устанавливает перевод прямо в архивы игры (VPK), пересчитывая все
контрольные суммы, которые проверяет клиент.

    install_ru.py                 найти игру и установить
    install_ru.py --path ПУТЬ     указать папку игры вручную
    install_ru.py --check         только проверить, ничего не менять
    install_ru.py --uninstall     вернуть всё как было
"""

import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import time
import zlib

APP_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(APP_DIR)


def _state_dir():
    """Where the backup and the log live.

    Kept outside the package folder on purpose: re-extracting or rebuilding the
    package must never destroy the backup an uninstall needs.
    """
    base = os.environ.get('LOCALAPPDATA') or ROOT
    return os.path.join(base, 'Dota2RuMidway')


BACKUP_DIR = os.path.join(_state_dir(), 'backup')
LOG_PATH = os.path.join(_state_dir(), 'install_log.txt')

# старые версии установщика держали резервную копию рядом с install.bat;
# если она есть, а новой нет - работаем с ней, чтобы откат не потерялся
LEGACY_BACKUP_DIR = os.path.join(ROOT, 'backup')
if not os.path.isfile(os.path.join(BACKUP_DIR, 'manifest.json')) \
        and os.path.isfile(os.path.join(LEGACY_BACKUP_DIR, 'manifest.json')):
    BACKUP_DIR = LEGACY_BACKUP_DIR

SETS = ['dark_carnival_game_mode', 'richpresence', 'dota', 'items',
        'abilities', 'leagues', 'hero_lore']

REDIRECTED = 'русский набор уже перенаправлен - сначала uninstall'

FRACTION = 28          # размер записи в секции хешей чанков
MD5, BLAKE3 = 0, 1
TOKEN_RE = re.compile(
    r'^(?P<indent>[ \t]*)"(?P<key>(?:[^"\\]|\\.)*)"(?P<gap>[ \t]+)'
    r'"(?P<value>(?:[^"\\]|\\.)*)"(?P<tail>.*)$')

LOG = []
QUIET = False
TASK_NAME = 'Dota2 RU Patch'
ENGINE_DIR = os.path.join(_state_dir(), 'engine')


def say(text=''):
    if not QUIET:
        print(text)
    LOG.append(text)


def fail(text):
    say()
    say('ОШИБКА: ' + text)
    write_log()
    sys.exit(1)


def write_log():
    try:
        if os.path.isfile(LOG_PATH) and os.path.getsize(LOG_PATH) > 1024 * 1024:
            # фоновая задача пишет в лог каждые две минуты - без обрезки он
            # вырос бы до мегабайтов за год
            os.replace(LOG_PATH, LOG_PATH + '.1')
        with open(LOG_PATH, 'a', encoding='utf-8') as f:
            f.write('\n=== %s ===\n' % time.strftime('%Y-%m-%d %H:%M:%S'))
            f.write('\n'.join(LOG) + '\n')
    except OSError:
        pass


# ---------------------------------------------------------------- игра

def normalize_path(path):
    """Привести любой из вариантов пути к .../game/dota."""
    path = os.path.abspath(path.strip().strip('"'))
    marker = os.path.join('game', 'dota')
    for _ in range(6):
        if os.path.isfile(os.path.join(path, 'pak01_dir.vpk')):
            return path
        if os.path.isdir(os.path.join(path, marker)) and \
                os.path.isfile(os.path.join(path, marker, 'pak01_dir.vpk')):
            return os.path.join(path, marker)
        parent = os.path.dirname(path)
        if parent == path:
            break
        path = parent
    return None


def steam_libraries():
    """Пути библиотек Steam из реестра и libraryfolders.vdf."""
    libs = []
    try:
        import winreg
    except ImportError:
        return libs
    steam_paths = []
    for root, key, name in (
            (winreg.HKEY_CURRENT_USER, r'Software\Valve\Steam', 'SteamPath'),
            (winreg.HKEY_LOCAL_MACHINE, r'SOFTWARE\WOW6432Node\Valve\Steam', 'InstallPath'),
            (winreg.HKEY_LOCAL_MACHINE, r'SOFTWARE\Valve\Steam', 'InstallPath')):
        try:
            with winreg.OpenKey(root, key) as k:
                value = winreg.QueryValueEx(k, name)[0]
                if value and value not in steam_paths:
                    steam_paths.append(value)
        except OSError:
            continue
    for steam in steam_paths:
        libs.append(steam)
        vdf = os.path.join(steam, 'steamapps', 'libraryfolders.vdf')
        if not os.path.isfile(vdf):
            continue
        try:
            with open(vdf, encoding='utf-8', errors='replace') as f:
                text = f.read()
        except OSError:
            continue
        for m in re.finditer(r'"path"\s+"([^"]+)"', text):
            candidate = m.group(1).replace('\\\\', '\\')
            if candidate not in libs:
                libs.append(candidate)
    return libs


def find_game():
    candidates = []
    for lib in steam_libraries():
        candidates.append(os.path.join(lib, 'steamapps', 'common', 'dota 2 beta'))
    for drive in 'CDEFGHIJKLMNOPQRSTUVWXYZ':
        for tail in ('SteamLibrary', 'Steam', os.path.join('Program Files (x86)', 'Steam'),
                     os.path.join('Program Files', 'Steam'), os.path.join('Games', 'SteamLibrary')):
            candidates.append(os.path.join(drive + ':\\', tail, 'steamapps', 'common', 'dota 2 beta'))
            candidates.append(os.path.join(drive + ':\\', tail, 'steamapps', 'common', 'dota 2 beta'))
    seen = set()
    for cand in candidates:
        if cand.lower() in seen:
            continue
        seen.add(cand.lower())
        found = normalize_path(cand)
        if found:
            return found
    return None


def game_is_running():
    # песочница тестов работает с копией архивов, запущенная игра её не касается
    if os.environ.get('DOTA2_RU_IGNORE_RUNNING'):
        return False
    try:
        out = subprocess.run(['tasklist', '/FI', 'IMAGENAME eq dota2.exe'],
                             capture_output=True, text=True, timeout=20).stdout
    except Exception:
        return False
    return 'dota2.exe' in out.lower()


# ---------------------------------------------------------------- vpk

class Vpk:
    def __init__(self, dota_dir):
        self.dir_path = os.path.join(dota_dir, 'pak01_dir.vpk')
        with open(self.dir_path, 'rb') as f:
            self.data = bytearray(f.read())
        (self.sig, self.ver, self.tree_size, self.file_data,
         self.arc_md5, self.other_md5, self.sig_size) = struct.unpack_from('<7I', self.data, 0)
        if self.sig != 0x55AA1234:
            fail('файл pak01_dir.vpk не похож на архив VPK')
        self.tree = self.data[28:28 + self.tree_size]
        self.section = self.data[28 + self.tree_size:28 + self.tree_size + self.arc_md5]
        self.arc_end = 28 + self.tree_size + self.arc_md5

    def archive_path(self, index):
        return os.path.join(os.path.dirname(self.dir_path), 'pak01_%03d.vpk' % index)

    def entry(self, name):
        key = name.encode('utf-8') + b'\x00'
        idx = self.tree.find(key)
        if idx < 0:
            return None
        rec = idx + len(key)
        crc, pad, folder, off, size = struct.unpack_from('<IHHII', self.tree, rec)
        return {'rec': rec, 'crc': crc, 'pad': pad, 'folder': folder, 'off': off, 'size': size}

    def set_entry_at(self, rec, crc, pad, folder, off, size):
        struct.pack_into('<IHHII', self.tree, rec, crc, pad, folder, off, size)

    def read(self, folder, off, size):
        with open(self.archive_path(folder), 'rb') as f:
            f.seek(off)
            return f.read(size)

    def write(self, folder, off, data):
        with open(self.archive_path(folder), 'r+b') as f:
            f.seek(off)
            f.write(data)

    def fractions(self):
        out = []
        for i in range(self.arc_md5 // FRACTION):
            a, h, off, ln = struct.unpack_from('<HHII', self.section, i * FRACTION)
            out.append({'i': i, 'archive': a, 'type': h, 'off': off, 'len': ln})
        return out

    def fraction_at(self, index):
        a, h, off, ln = struct.unpack_from('<HHII', self.section, index * FRACTION)
        return {'i': index, 'archive': a, 'type': h, 'off': off, 'len': ln}

    def chunk_digest(self, fr, path):
        with open(path, 'rb') as f:
            f.seek(fr['off'])
            blob = f.read(fr['len'])
        if fr['type'] == MD5:
            return hashlib.md5(blob).digest()[:16]
        import blake3
        return blake3.blake3(blob).digest()[:16]

    def refresh_chunks(self, archive, ranges):
        """Пересчитать хеши чанков архива, пересекающихся с изменёнными диапазонами."""
        changed = 0
        path = self.archive_path(archive)
        for fr in self.fractions():
            if fr['archive'] != archive:
                continue
            if not any(fr['off'] < o + l and o < fr['off'] + fr['len'] for o, l in ranges):
                continue
            with open(path, 'rb') as f:
                f.seek(fr['off'])
                blob = f.read(fr['len'])
            if fr['type'] == MD5:
                digest = hashlib.md5(blob).digest()[:16]
            else:
                import blake3
                digest = blake3.blake3(blob).digest()[:16]
            self.section[fr['i'] * FRACTION + 12:fr['i'] * FRACTION + 28] = digest
            changed += 1
        return changed

    def refresh_checksums(self):
        """Три суммы в хвосте: md5(tree) | md5(секция) | md5(файл[0 : arc_end+32]).

        Третья сумма покрывает и первые две, поэтому её считают после того,
        как первые две записаны в файл.
        """
        self.data[28:28 + self.tree_size] = self.tree
        self.data[28 + self.tree_size:self.arc_end] = self.section
        self.data[self.arc_end:self.arc_end + 16] = hashlib.md5(bytes(self.tree)).digest()
        self.data[self.arc_end + 16:self.arc_end + 32] = hashlib.md5(bytes(self.section)).digest()
        self.data[self.arc_end + 32:self.arc_end + 48] = \
            hashlib.md5(bytes(self.data[:self.arc_end + 32])).digest()

    def save(self):
        with open(self.dir_path, 'wb') as f:
            f.write(self.data)

    def check_checksums(self):
        tree_md5 = hashlib.md5(bytes(self.data[28:28 + self.tree_size])).digest()
        section_md5 = hashlib.md5(bytes(self.data[28 + self.tree_size:self.arc_end])).digest()
        whole_md5 = hashlib.md5(bytes(self.data[:self.arc_end + 32])).digest()
        return (self.data[self.arc_end:self.arc_end + 16] == tree_md5
                and self.data[self.arc_end + 16:self.arc_end + 32] == section_md5
                and self.data[self.arc_end + 32:self.arc_end + 48] == whole_md5)


def parse_localization_dir(vpk):
    """{набор: {язык: запись}} для каталога resource/localization."""
    marker = b'resource/localization\x00'
    idx = vpk.tree.find(marker)
    if idx < 0:
        fail('в архиве нет каталога resource/localization')
    pos = idx + len(marker)
    out = {}
    while True:
        end = vpk.tree.find(b'\x00', pos)
        if end < 0:
            break
        name = bytes(vpk.tree[pos:end]).decode('utf-8', 'replace')
        if name == '':
            break
        rec = end + 1
        if rec + 18 > len(vpk.tree):
            break
        crc, preload, folder, off, size, tail = struct.unpack_from('<IHHIIH', vpk.tree, rec)
        if tail != 0xFFFF:
            break
        if folder > 100000 or size > 400 * 1024 * 1024 or off > 400 * 1024 * 1024:
            break
        pos = rec + 18 + preload
        if '_' not in name:
            continue
        set_name, _, lang = name.rpartition('_')
        if set_name and lang:
            out.setdefault(set_name, {})[lang] = {
                'rec': rec, 'crc': crc, 'pad': preload, 'folder': folder, 'off': off,
                'size': size}
    return out


def token_map(text):
    out = {}
    for line in text.splitlines():
        m = TOKEN_RE.match(line)
        if m and m.group('key') not in ('lang', 'Language', 'Tokens'):
            out.setdefault(m.group('key'), m.group('value'))
    return out


def entry_map(text):
    """{ключ: значение} - значения могут идти несколько строк, как в игре."""
    parts = text.split('\n')
    out = {}
    for key, start, end in find_entries(parts):
        line = parts[start].rstrip('\r')
        match = KEY_LINE.match(line)
        if not match:
            continue
        rest = match.group(2)
        stripped = rest.lstrip()
        if not stripped.startswith('"'):
            continue
        offset = match.start(2) + (len(rest) - len(stripped))
        value, _end = scan_value(parts, start, offset + 1)
        out[key] = value.replace('\r\n', '\n')
    return out


def escape_value(value):
    return re.sub(r'(?<!\\)"', r'\\"', value)


KEY_LINE = re.compile(r'^[ \t]*"((?:[^"\\]|\\.)*)"[ \t]*(.*)$')


def escape_value(value):
    return re.sub(r'(?<!\\)"', r'\\"', value)


def scan_value(parts, i, j):
    """Прочитать значение в кавычках, которое может продолжаться на других строках."""
    out = []
    while i < len(parts):
        part = parts[i]
        while j < len(part):
            ch = part[j]
            if ch == '\\' and j + 1 < len(part):
                out.append(part[j:j + 2])
                j += 2
                continue
            if ch == '"':
                return ''.join(out), i + 1
            out.append(ch)
            j += 1
        out.append('\n')
        i += 1
        j = 0
    return ''.join(out), len(parts)


STRUCTURAL_KEYS = {'lang', 'Language', 'Tokens'}


def find_entries(parts):
    """[(key, start, end)] - end не включается, запись может занять несколько строк."""
    entries = []
    i = 0
    while i < len(parts):
        match = KEY_LINE.match(parts[i].rstrip('\r'))
        if not match:
            i += 1
            continue
        key = match.group(1)
        rest = match.group(2)
        stripped = rest.lstrip()
        if stripped.startswith('"'):
            offset = match.start(2) + (len(rest) - len(stripped))
            _value, end = scan_value(parts, i, offset + 1)
        elif key in STRUCTURAL_KEYS:
            # у служебных ключей значения нет: следующая строка - уже другая запись
            end = i + 1
        else:
            # значение может начинаться на следующей строке
            end = i + 1
            for j in range(i + 1, len(parts)):
                head = parts[j].rstrip('\r').lstrip()
                if not head:
                    continue
                if head.startswith('"'):
                    pos = len(parts[j]) - len(parts[j].lstrip())
                    _value, end = scan_value(parts, j, pos + 1)
                break
        entries.append((key, i, end))
        i = end
    return entries


def tokens_block(parts):
    """(open_line, close_line) блока Tokens; (None, None), если блока нет.

    Скобки считаются с учётом строк в кавычках и комментариев: в значениях
    встречаются плейсхолдеры вида {s:player_name}, и простой подсчёт соврёт.
    """
    open_line = None
    for i, line in enumerate(parts):
        if re.match(r'^[ \t]*"Tokens"[ \t]*$', line.rstrip('\r')):
            for j in range(i + 1, len(parts)):
                if parts[j].strip().startswith('{'):
                    open_line = j
                    break
            break
    if open_line is None:
        return None, None
    depth = 0
    in_string = False
    for i in range(open_line, len(parts)):
        line = parts[i]
        j = 0
        while j < len(line):
            ch = line[j]
            if in_string:
                if ch == '\\':
                    j += 2
                    continue
                if ch == '"':
                    in_string = False
                j += 1
                continue
            if ch == '"':
                in_string = True
                j += 1
                continue
            if ch == '/' and line[j:j + 2] == '//':
                break
            if ch == '{':
                depth += 1
            elif ch == '}':
                depth -= 1
                if depth == 0:
                    return open_line, i
            j += 1
    return open_line, None


def merge_file(text, values):
    """Подставить переводы в файл набора.

    Файл режется по LF (смешанные переводы строк у Valve), а записи
    отслеживаются целиком: значение может идти несколько строк, и при
    построчном разборе такой ключ не нашёлся бы и добавился бы второй раз.
    Новые ключи попадают внутрь блока Tokens - снаружи игра их не видит.
    """
    parts = text.split('\n')
    entries = find_entries(parts)
    starts = {entry[1]: entry for entry in entries}
    known = {entry[0] for entry in entries}
    crlf = sum(1 for p in parts if p.endswith('\r'))
    cr = '\r' if crlf * 2 >= len(parts) else ''
    open_line, close_line = tokens_block(parts)

    out = []
    done = set()
    insert_at = None
    i = 0
    while i < len(parts):
        entry = starts.get(i)
        if entry is None:
            out.append(parts[i])
            if open_line is not None and i == open_line:
                insert_at = len(out)
            i += 1
            continue
        key, _start, end = entry
        if key in values and key not in done:
            indent = parts[i][:len(parts[i]) - len(parts[i].lstrip())]
            tail = '\r' if parts[end - 1].endswith('\r') else ''
            out.append('%s"%s"\t\t"%s"%s' % (indent, key, escape_value(values[key]), tail))
            done.add(key)
        else:
            out.extend(parts[i:end])
        if open_line is not None and close_line is not None and open_line < i < close_line:
            insert_at = len(out)
        i = end

    missing = [(k, v) for k, v in values.items() if k not in known]
    if missing:
        gap = '\t\t' if any(p.strip() == '{' for p in parts[:6]) else '\t'
        block = ['%s"%s"\t\t"%s"%s' % (gap, k, escape_value(v), cr) for k, v in missing]
        if insert_at is None:
            insert_at = len(out)
            for index in range(len(out) - 1, -1, -1):
                if out[index].strip() == '}':
                    insert_at = index
                    break
        out[insert_at:insert_at] = block
    return '\n'.join(out)


# ---------------------------------------------------------------- установка

def load_payload():
    with open(os.path.join(APP_DIR, 'translations.json'), encoding='utf-8') as f:
        translations = json.load(f)
    with open(os.path.join(APP_DIR, 'english.json'), encoding='utf-8') as f:
        english = json.load(f)
    return translations, english


def read_manifest():
    path = os.path.join(BACKUP_DIR, 'manifest.json')
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, encoding='utf-8') as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def valve_values(vpk, manifest, set_name):
    """Переводы Valve для набора: её собственный русский набор (из манифеста)."""
    info = (manifest or {}).get('sets', {}).get(set_name)
    if not info:
        return {}
    ru_old = info['ru_entry']
    try:
        blob = vpk.read(ru_old[2], ru_old[3], ru_old[4])
    except OSError:
        blob = None
    if blob is not None and (zlib.crc32(blob) & 0xFFFFFFFF) == ru_old[0]:
        return token_map(blob.decode('utf-8-sig', 'replace'))
    return backup_values(manifest, set_name)


def backup_values(manifest, set_name):
    """Переводы Valve из резервной копии.

    Если Valve не перевела набор, её русский файл совпадает с файлом другого
    языка, и мы пишем свой перевод прямо в этот слот. Оригинал Valve после
    этого остаётся только в резервной копии - без неё установщик не может
    отличить её перевод от нашего и пропускает обновление набора целиком.
    """
    info = (manifest or {}).get('sets', {}).get(set_name)
    if not info:
        return {}
    ru_old = info['ru_entry']
    donor = info['donor_entry']
    if (donor[2], donor[3]) != (ru_old[2], ru_old[3]):
        return {}          # в бэкапе лежит файл донора, а не русский набор
    path = os.path.join(BACKUP_DIR, 'ranges.bin')
    if not os.path.isfile(path):
        return {}
    with open(path, 'rb') as f:
        blob = f.read()
    chunk = blob[info['blob_off']:info['blob_off'] + info['blob_len']][:ru_old[4]]
    if len(chunk) != ru_old[4]:
        return {}
    if (zlib.crc32(chunk) & 0xFFFFFFFF) != ru_old[0]:
        return {}
    return token_map(chunk.decode('utf-8-sig', 'replace'))


def plan(vpk, loc, translations, english, manifest, addon_en=None):
    """Что именно будет записано. Возвращает список решений по наборам."""
    addon_en = addon_en or {}
    plan_items = []
    for set_name in SETS:
        item = {'set': set_name, 'apply': {}, 'stale': [], 'valve': [], 'missing': [],
                'addon': [], 'donor': None, 'data': None, 'ru_entry': None,
                'donor_entry': None, 'installed': False}
        if set_name not in loc or 'russian' not in loc[set_name]:
            item['error'] = 'в архиве нет русского набора'
            plan_items.append(item)
            continue
        if 'english' not in loc[set_name]:
            item['error'] = 'в архиве нет английского набора'
            plan_items.append(item)
            continue
        ru_entry = loc[set_name]['russian']
        en_entry = loc[set_name]['english']
        # русский набор, делящий слот с другим языком, - это наша прошлая
        # установка: перевод лежит в слоте донора
        shared = [lang for lang, e in loc[set_name].items()
                  if lang != 'russian' and e['folder'] == ru_entry['folder']
                  and e['off'] == ru_entry['off']]
        en_text = vpk.read(en_entry['folder'], en_entry['off'], en_entry['size']).decode('utf-8-sig', 'replace')
        en_now = token_map(en_text)
        ru_text = vpk.read(ru_entry['folder'], ru_entry['off'], ru_entry['size']).decode('utf-8-sig', 'replace')
        ru_now = token_map(ru_text)
        ru_entries = entry_map(ru_text)
        # что Valve переводила сама: её оригинальный русский набор
        valve_now = valve_values(vpk, manifest, set_name) if shared else ru_now
        snapshot = english.get(set_name, {})
        for key, value in translations.get(set_name, {}).items():
            if key not in en_now:
                # Valve переносила строки ивента в файл аддона - там они уже
                # переведены самой Valve, нам они больше не нужны
                if key in addon_en:
                    item['addon'].append(key)
                else:
                    item['missing'].append(key)
                continue
            if key in snapshot and snapshot[key] != en_now[key]:
                item['stale'].append(key)
                continue
            current = valve_now.get(key)
            if current is not None and current != en_now[key]:
                item['valve'].append(key)
                continue
            item['apply'][key] = value
        item['ru_entry'] = ru_entry
        if shared:
            # перевод уже стоит в этом слоте - обновляем его на месте
            item['donor'] = shared[0]
            item['donor_entry'] = loc[set_name][shared[0]]
            if not valve_now:
                # оригинал Valve недоступен - непонятно, где её перевод, а
                # где наш, поэтому содержимое слота не трогаем
                item['installed'] = True
                plan_items.append(item)
                continue
            if all(ru_entries.get(k) == escape_value(v) for k, v in item['apply'].items()):
                item['installed'] = True
                plan_items.append(item)
                continue
        merged = merge_file(ru_text, item['apply'])
        data = merged.encode('utf-8')
        if not data.startswith(b'\xef\xbb\xbf'):
            data = b'\xef\xbb\xbf' + data
        item['data'] = data
        if not shared:
            # донор: слот другого языка, минимальный из подходящих по размеру
            donors = [(lang, e) for lang, e in loc[set_name].items()
                      if lang not in ('russian', 'english') and e['size'] >= len(data)]
            donors.sort(key=lambda t: t[1]['size'])
            if donors:
                item['donor'], item['donor_entry'] = donors[0]
            else:
                item['error'] = 'нет слота нужного размера (%d байт)' % len(data)
        elif item['donor_entry']['size'] < len(data):
            item['error'] = 'нет слота нужного размера (%d байт)' % len(data)
        plan_items.append(item)
    return plan_items


def backup_matches(loc, manifest):
    """Резервная копия применима, только если патч всё ещё стоит в дереве.

    После установки русская запись набора смотрит в слот донора. Если игра
    обновилась, дерево и слоты другие, и восстанавливать по старой копии
    нельзя - иначе в дерево попадут чужие смещения и пакет станет битым.
    """
    sets = manifest.get('sets', {})
    if not sets:
        return False
    for set_name, info in sets.items():
        donor = info['donor_entry']
        now = loc.get(set_name, {}).get('russian')
        if now is None:
            return False
        # размер в дереве - это размер нашего файла, а не файла Valve,
        # поэтому сверяем только архив и смещение
        if (now['folder'], now['off']) != (donor[2], donor[3]):
            return False
        other = loc.get(set_name, {}).get(info['donor_lang'])
        if other is None or (other['folder'], other['off'], other['size']) != \
                (donor[2], donor[3], donor[4]):
            return False
    return True


def check_tree(vpk, loc):
    """Пакет должен быть целым, а записи дерева - соответствовать архивам.

    После обновления игры часть архивов заменяется, а дерево - нет, и
    запись начинает указывать на чужой файл. Клиент читает не то и падает с
    «Content file pak01.vpk is corrupt». Такое состояние чинится проверкой
    целостности в Steam.
    """
    broken = []
    if not vpk.check_checksums():
        broken.append('pak01_dir.vpk (контрольные суммы)')
    for set_name, langs in loc.items():
        for lang, e in langs.items():
            if lang != 'russian':
                continue
            if e['pad'] or e['folder'] == 0x7FFF:
                continue        # данные лежат в самом дереве, CRC считается иначе
            try:
                blob = vpk.read(e['folder'], e['off'], e['size'])
            except OSError:
                broken.append('%s_%s' % (set_name, lang))
                continue
            if (zlib.crc32(blob) & 0xFFFFFFFF) != e['crc']:
                broken.append('%s_%s' % (set_name, lang))
    return broken


def restore_stale_donors(vpk, loc):
    """Вернуть оригинальные байты в слоты, которые занимала прошлая установка.

    После обновления игры Steam перекачивает не все архивы: в тех, чьё
    содержимое не менялось, остаётся наш прошлый перевод, а дерево уже новое -
    и хеши чанков не сходятся, игра падает с «Content file ... is corrupt».

    Оригинальные байты лежат в резервной копии (ranges.bin), поэтому слот можно
    вернуть самому, без проверки целостности в Steam.

    Возвращает список восстановленных диапазонов (архив, смещение, длина).
    """
    manifest_path = os.path.join(BACKUP_DIR, 'manifest.json')
    blob_path = os.path.join(BACKUP_DIR, 'ranges.bin')
    if not (os.path.isfile(manifest_path) and os.path.isfile(blob_path)):
        return [], []
    with open(manifest_path, encoding='utf-8') as f:
        manifest = json.load(f)
    with open(blob_path, 'rb') as f:
        blob = f.read()

    ranges = []
    fixed = []
    for set_name, info in manifest.get('sets', {}).items():
        donor = info['donor_entry']
        ru = loc.get(set_name, {}).get('russian')
        # 1. дерево может ещё указывать на наш слот
        if ru and (ru['folder'], ru['off']) == (donor[2], donor[3]):
            healthy = False
            try:
                current = vpk.read(ru['folder'], ru['off'], ru['size'])
                healthy = (zlib.crc32(current) & 0xFFFFFFFF) == ru['crc']
            except OSError:
                healthy = False
            if healthy:
                # перевод на месте и цел - ничего не трогаем
                continue
            # слот перестал быть нашим (Steam перекачал архив) - возвращаем
            # запись Valve, но только если она ещё актуальна для этой сборки
            ru_old = info['ru_entry']
            path = vpk.archive_path(ru_old[2])
            valid = False
            if os.path.exists(path):
                with open(path, 'rb') as f:
                    f.seek(ru_old[3])
                    blob_at = f.read(ru_old[4])
                valid = (zlib.crc32(blob_at) & 0xFFFFFFFF) == ru_old[0]
            if valid:
                vpk.set_entry_at(ru['rec'], ru_old[0], ru_old[1], ru_old[2], ru_old[3], ru_old[4])
                fixed.append(set_name)
                continue
        # 2. в архиве по нашему слоту может лежать наш старый перевод -
        #    тогда возвращаем оригинальные байты
        original = blob[info['blob_off']:info['blob_off'] + info['blob_len']]
        path = vpk.archive_path(donor[2])
        if not original or not os.path.exists(path):
            continue
        with open(path, 'rb') as f:
            f.seek(donor[3])
            current = f.read(len(original))
        if current == original:
            continue                       # там уже оригинал
        if b'"russian"' not in current[:400]:
            continue                       # там файл Valve, его не трогаем
        vpk.write(donor[2], donor[3], original)
        ranges.append((donor[2], donor[3], len(original)))
    return ranges, fixed


def install(dota_dir, check_only=False):
    vpk = Vpk(dota_dir)
    loc = parse_localization_dir(vpk)
    translations, english = load_payload()
    old_manifest = read_manifest()
    addon_en = addon_tokens(dota_dir)
    items = plan(vpk, loc, translations, english, old_manifest, addon_en)

    say('Игра: %s' % dota_dir)
    say('Наборов локализации в архиве: %d' % len(loc))
    say()
    say('%-24s %9s %9s %9s %9s %9s' % ('набор', 'переводов', 'устарело', 'есть у Valve',
                                      'в аддоне', 'нет ключа'))
    total_apply = 0
    for it in items:
        if it.get('error'):
            say('%-24s %s' % (it['set'], it['error']))
            continue
        say('%-24s %9d %9d %9d %9d %9d%s' % (it['set'], len(it['apply']), len(it['stale']),
                                              len(it['valve']), len(it['addon']),
                                              len(it['missing']),
                                              '  (уже стоит)' if it.get('installed') else ''))
        total_apply += len(it['apply'])
    say()
    say('Будет применено переводов: %d' % total_apply)

    if check_only:
        say('Режим проверки - файлы не изменялись.')
        return

    # после обновления игры в неперекачанных архивах остаётся наш прошлый
    # перевод, а дерево может ещё указывать на наш слот - чиним и то и другое
    healed, fixed_sets = restore_stale_donors(vpk, loc)
    if healed or fixed_sets:
        say('Восстановлено после обновления игры: файлов %d, наборов %d'
            % (len(healed), len(fixed_sets)))
        # дерево поправлено в памяти - план строим по нему же
        loc = parse_localization_dir(vpk)
        items = plan(vpk, loc, translations, english, old_manifest)

    broken = check_tree(vpk, loc)
    if broken:
        say()
        say('Файлы игры сейчас в несогласованном состоянии (не совпадают: %s).'
            % ', '.join(broken[:6]))
        say('Так бывает, если игру обновили поверх установленного патча.')
        say('Что делать: Steam -> Dota 2 -> Свойства -> Установленные файлы ->')
        say('«Проверить целостность файлов игры». После этого запустите install.bat.')
        write_log()
        return

    to_write = [it for it in items if not it.get('error') and not it.get('installed')]
    installed = [it['set'] for it in items if it.get('installed')]
    if installed:
        say()
        say('Уже стоит с нашим переводом: %s' % ', '.join(installed))
    if not to_write:
        say()
        say('Перевод уже установлен, всё в порядке. Переустанавливать не нужно.')
        patch_addon_panorama(dota_dir)
        addon, _count = patch_addon(dota_dir, translations, english)
        record_addon(addon)
        record_build_id(dota_dir)
        write_log()
        return

    manifest = {'version': 1, 'when': time.strftime('%Y-%m-%d %H:%M:%S'),
                'buildid': current_build_id(dota_dir), 'sets': {}}
    ranges_blob = bytearray()
    written = []
    # наборы, которые мы не трогаем, переносим в новый манифест вместе с их
    # кусками оригинала, иначе откат их не восстановит
    old_blob = b''
    old_blob_path = os.path.join(BACKUP_DIR, 'ranges.bin')
    if os.path.isfile(old_blob_path):
        with open(old_blob_path, 'rb') as f:
            old_blob = f.read()
    for set_name, info in (old_manifest.get('sets') or {}).items():
        if any(it['set'] == set_name for it in to_write):
            continue
        chunk = old_blob[info['blob_off']:info['blob_off'] + info['blob_len']]
        if not chunk:
            continue
        ranges_blob += chunk
        info = dict(info)
        info['blob_off'] = len(ranges_blob) - len(chunk)
        manifest['sets'][set_name] = info
    touched = [vpk.dir_path]
    for it in to_write:
        path = vpk.archive_path(it['donor_entry']['folder'])
        if path not in touched:
            touched.append(path)
    touched.append(addon_file(dota_dir))
    touched.append(addon_panorama_file(dota_dir))
    times = collect_times(dota_dir, touched, old_manifest)

    for it in to_write:
        donor = it['donor_entry']
        data = it['data']
        original = vpk.read(donor['folder'], donor['off'], len(data))
        ranges_blob += original
        vpk.write(donor['folder'], donor['off'], data)
        ru = it['ru_entry']
        vpk.set_entry_at(ru['rec'], zlib.crc32(data) & 0xFFFFFFFF, ru['pad'],
                         donor['folder'], donor['off'], len(data))
        manifest['sets'][it['set']] = {
            'ru_entry': [ru['crc'], ru['pad'], ru['folder'], ru['off'], ru['size']],
            'donor_lang': it['donor'],
            'donor_entry': [donor['crc'], donor['pad'], donor['folder'], donor['off'], donor['size']],
            'blob_off': len(ranges_blob) - len(data),
            'blob_len': len(data),
        }
        written.append((donor['folder'], donor['off'], len(data)))
        say('записан %-24s %7d байт (слот языка %s)' % (it['set'], len(data), it['donor']))

    changed = {}
    for folder, off, ln in written:
        changed.setdefault(folder, []).append((off, ln))
    for folder, off, ln in healed:
        changed.setdefault(folder, []).append((off, ln))
    # remember the original hashes of the chunks we are about to change, so the
    # uninstall can put them back and then prove the archives are original
    saved_chunks = []
    for folder, ranges in changed.items():
        for fr in vpk.fractions():
            if fr['archive'] != folder:
                continue
            if not any(fr['off'] < o + l and o < fr['off'] + fr['len'] for o, l in ranges):
                continue
            i = fr['i']
            saved_chunks.append([folder, i, bytes(vpk.section[i * FRACTION + 12:i * FRACTION + 28]).hex()])
    # исходные хеши Valve из прошлого манифеста важнее текущих: если мы
    # правили этот чанк раньше, в файле лежит уже наш хеш, а не Valve's
    original_digests = {(f, i): d for f, i, d in (old_manifest.get('chunks') or [])}
    for entry in saved_chunks:
        key = (entry[0], entry[1])
        if key in original_digests:
            entry[2] = original_digests[key]
    known = {(f, i) for f, i, _ in saved_chunks}
    for (folder, index), digest in original_digests.items():
        if (folder, index) not in known:
            saved_chunks.append([folder, index, digest])
    manifest['chunks'] = saved_chunks
    manifest['checksums'] = old_manifest.get('checksums') or [
        bytes(vpk.data[vpk.arc_end + k * 16:vpk.arc_end + k * 16 + 16]).hex() for k in range(3)]
    for folder, ranges in changed.items():
        n = vpk.refresh_chunks(folder, ranges)
        say('архив %03d: пересчитано хешей чанков - %d' % (folder, n))
    vpk.refresh_checksums()
    vpk.save()

    addon, addon_count = patch_addon(dota_dir, translations, english)
    if addon:
        manifest['addon'] = addon
    elif old_manifest.get('addon'):
        # файл аддона мы в этот раз не трогали - откат всё равно должен знать,
        # какой это была наша версия файла
        manifest['addon'] = old_manifest['addon']

    os.makedirs(BACKUP_DIR, exist_ok=True)
    with open(os.path.join(BACKUP_DIR, 'manifest.json'), 'w', encoding='utf-8') as f:
        json.dump(manifest, f, ensure_ascii=False, indent=1)
    with open(os.path.join(BACKUP_DIR, 'ranges.bin'), 'wb') as f:
        f.write(ranges_blob)

    # panorama дописывает свой ключ в манифест сам - вызываем после записи
    patch_addon_panorama(dota_dir)
    # время файлов возвращаем в конце: до этого мы переписали и архивы, и
    # файлы аддона
    apply_times(dota_dir, times)
    manifest['times'] = times
    with open(os.path.join(BACKUP_DIR, 'manifest.json'), 'w', encoding='utf-8') as f:
        json.dump(manifest, f, ensure_ascii=False, indent=1)

    verify(dota_dir, translations, english)


def addon_file(dota_dir, name='addon_russian.txt'):
    return os.path.join(dota_dir, '..', 'dota_addons', 'dark_carnival', 'resource', name)


def addon_tokens(dota_dir, name='addon_english.txt'):
    """Ключи аддонного файла локализации (если он есть)."""
    path = addon_file(dota_dir, name)
    if not os.path.exists(path):
        return {}
    with open(path, encoding='utf-8-sig', errors='replace') as f:
        return token_map(f.read())


def sha256_file(path):
    with open(path, 'rb') as f:
        return hashlib.sha256(f.read()).hexdigest()


def addon_values(translations, english, addon_en, addon_ru):
    """Наши переводы для строк, которые Valve перенесла в файл аддона.

    Берём только то, чего Valve не перевела: её собственный перевод не трогаем,
    а если английский текст строки изменился с момента нашего перевода, то
    перевод устарел и его применять нельзя.
    """
    out = {}
    for set_name, values in translations.items():
        snapshot = english.get(set_name, {})
        for key, value in values.items():
            if key in out or key not in addon_en:
                continue
            if key in snapshot and snapshot[key] != addon_en[key]:
                continue          # английский текст изменился - перевод устарел
            current = addon_ru.get(key)
            if current is not None and current != addon_en[key]:
                continue          # Valve уже перевела - её текст не трогаем
            out[key] = value
    return out


def patch_addon(dota_dir, translations, english):
    """Дописать наши переводы в файл локализации аддона.

    10 декабря Valve перенесла строки ивента из наборов VPK в собственный файл
    аддона (dota_addons/dark_carnival/resource/addon_russian.txt) и перевела
    часть из них сама. Файл аддона - обычный файл на диске, а не архив, поэтому
    его можно править напрямую, без пересчёта хешей.

    Steam переписывает этот файл при каждом обновлении, поэтому резервная копия
    снимается с файла, который мы меняем, а откат возвращает его только пока
    файл остаётся нашим.
    """
    path = addon_file(dota_dir)
    en_path = addon_file(dota_dir, 'addon_english.txt')
    if not (os.path.exists(path) and os.path.exists(en_path)):
        return None, 0
    with open(en_path, encoding='utf-8-sig', errors='replace') as f:
        en_text = f.read()
    with open(path, 'rb') as f:
        original = f.read()
    text = original.decode('utf-8-sig', 'replace')
    addon_en = token_map(en_text)
    addon_ru = token_map(text)

    values = addon_values(translations, english, addon_en, addon_ru)
    if not values and '"addon_game_name"' in text:
        return None, 0

    if '"addon_game_name"' not in text:
        # старые сборки: у аддона не было русского названия режима
        lines = text.split('\r\n') if '\r\n' in text else text.split('\n')
        newline = '\r\n' if '\r\n' in text else '\n'
        for index, line in enumerate(lines):
            if line.strip() == '{':
                lines.insert(index + 1,
                             '\t\t"addon_game_name"\t\t\t\t\t\t\t\t"Балаган безумия"')
                break
        text = newline.join(lines)

    merged = merge_file(text, values)
    data = merged.encode('utf-8')
    if not data.startswith(b'\xef\xbb\xbf'):
        data = b'\xef\xbb\xbf' + data

    # если файл уже наш - резервную копию не перезаписываем, иначе откат
    # вернёт нашу версию вместо файла Valve
    manifest = read_manifest()
    info = manifest.get('addon')
    ours = info and info.get('patched_sha256') == \
        hashlib.sha256(original).hexdigest()
    if ours:
        info = dict(info)
    else:
        os.makedirs(BACKUP_DIR, exist_ok=True)
        with open(os.path.join(BACKUP_DIR, 'addon_russian.txt'), 'wb') as f:
            f.write(original)
        info = {'backup_sha256': hashlib.sha256(original).hexdigest()}
    info['patched_sha256'] = hashlib.sha256(data).hexdigest()
    times = collect_times(dota_dir, [path], manifest)
    with open(path, 'wb') as f:
        f.write(data)
    apply_times(dota_dir, times)
    if values:
        say('аддон: записано переводов - %d' % len(values))
    return info, len(values)


def record_addon(addon):
    """Запомнить в манифесте, что именно мы дописали в файл аддона."""
    if not addon:
        return
    manifest = read_manifest()
    manifest['addon'] = addon
    os.makedirs(BACKUP_DIR, exist_ok=True)
    with open(os.path.join(BACKUP_DIR, 'manifest.json'), 'w', encoding='utf-8') as f:
        json.dump(manifest, f, ensure_ascii=False, indent=1)


def record_build_id(dota_dir):
    """Запомнить сборку игры, на которую наложен перевод."""
    manifest = read_manifest()
    if not manifest:
        return
    manifest['buildid'] = current_build_id(dota_dir)
    os.makedirs(BACKUP_DIR, exist_ok=True)
    with open(os.path.join(BACKUP_DIR, 'manifest.json'), 'w', encoding='utf-8') as f:
        json.dump(manifest, f, ensure_ascii=False, indent=1)


def addon_panorama_file(dota_dir):
    """Файл Panorama с названием режима.

    Valve его не поставляет, а без него в меню ивента английское название.
    Файл лежит в папке аддона, которую Steam переписывает при обновлении,
    поэтому его надо возвращать - манифест хранит хеш нашей версии.
    """
    return os.path.join(dota_dir, '..', 'dota_addons', 'dark_carnival',
                        'panorama', 'localization', 'addon_russian.txt')


PANORAMA_TEMPLATE = (
    '"lang"\n'
    '{\n'
    '\t"Language"\t\t"russian"\n'
    '\t"Tokens"\n'
    '\t{\n'
    '\t\t"addon_game_name"\t\t\t\t\t\t\t\t"Балаган безумия"\n'
    '\t}\n'
    '}\n')


def patch_addon_panorama(dota_dir):
    """Вернуть название режима в меню ивента."""
    path = addon_panorama_file(dota_dir)
    if os.path.exists(path):
        with open(path, 'rb') as f:
            original = f.read()
        text = original.decode('utf-8-sig', 'replace')
        merged = merge_file(text, {'addon_game_name': 'Балаган безумия'})
    else:
        original = None
        merged = PANORAMA_TEMPLATE
    data = merged.encode('utf-8')
    if not data.startswith(b'\xef\xbb\xbf'):
        data = b'\xef\xbb\xbf' + data

    manifest = read_manifest()
    info = manifest.get('panorama')
    ours = info and info.get('patched_sha256') == hashlib.sha256(original).hexdigest() \
        if original is not None else False
    if not ours:
        os.makedirs(BACKUP_DIR, exist_ok=True)
        if original is not None:
            with open(os.path.join(BACKUP_DIR, 'addon_panorama.txt'), 'wb') as f:
                f.write(original)
        info = {'backup_sha256': hashlib.sha256(original).hexdigest() if original else None}
    info['patched_sha256'] = hashlib.sha256(data).hexdigest()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    times = collect_times(dota_dir, [path], manifest)
    with open(path, 'wb') as f:
        f.write(data)
    apply_times(dota_dir, times)
    manifest['panorama'] = info
    os.makedirs(BACKUP_DIR, exist_ok=True)
    with open(os.path.join(BACKUP_DIR, 'manifest.json'), 'w', encoding='utf-8') as f:
        json.dump(manifest, f, ensure_ascii=False, indent=1)
    return info



def verify(dota_dir, translations=None, english=None):
    vpk = Vpk(dota_dir)
    say()
    if not vpk.check_checksums():
        fail('контрольные суммы архива не сошлись после записи')
    say('Контрольные суммы архива: OK')
    manifest_path = os.path.join(BACKUP_DIR, 'manifest.json')
    written_sets = 0
    if os.path.isfile(manifest_path):
        with open(manifest_path, encoding='utf-8') as f:
            manifest = json.load(f)
        written_sets = len(manifest['sets'])
        loc = parse_localization_dir(vpk)
        bad = 0
        for set_name in manifest['sets']:
            e = loc.get(set_name, {}).get('russian')
            if e is None:
                say('  ! нет записи %s' % set_name)
                bad += 1
                continue
            data = vpk.read(e['folder'], e['off'], e['size'])
            if (zlib.crc32(data) & 0xFFFFFFFF) != e['crc']:
                say('  ! CRC не сошёлся: %s' % set_name)
                bad += 1
        if bad:
            fail('проверка записей не прошла (%d)' % bad)
        if written_sets:
            say('Записи локализации: OK (%d наборов)' % written_sets)
    if translations and english:
        addon_path = addon_file(dota_dir)
        en_path = addon_file(dota_dir, 'addon_english.txt')
        if os.path.exists(addon_path) and os.path.exists(en_path):
            with open(addon_path, encoding='utf-8-sig', errors='replace') as f:
                ru = token_map(f.read())
            with open(en_path, encoding='utf-8-sig', errors='replace') as f:
                en = token_map(f.read())
            wanted = addon_values(translations, english, en, ru)
            missing = [k for k, v in wanted.items() if ru.get(k) != v]
            if missing:
                say('  ! в файле аддона не хватает переводов: %d' % len(missing))
            else:
                say('Файл аддона: OK (%d переводов)' % len(wanted))
    say()
    if not written_sets:
        say('Ничего не записано: русские наборы уже перенаправлены на прошлую')
        say('установку, а откатить её уже нечем (игра обновлялась). Что делать:')
        say('Steam -> Dota 2 -> Свойства -> Установленные файлы ->')
        say('«Проверить целостность файлов игры», затем запустите install.bat заново.')
        return
    say('Готово. Запустите Dota 2 - ивент будет на русском.')


def uninstall(dota_dir, quiet=False):
    manifest_path = os.path.join(BACKUP_DIR, 'manifest.json')
    blob_path = os.path.join(BACKUP_DIR, 'ranges.bin')
    if not os.path.isfile(manifest_path) or not os.path.isfile(blob_path):
        if not quiet:
            say('Резервных копий нет - устанавливать нечего.')
        return
    with open(manifest_path, encoding='utf-8') as f:
        manifest = json.load(f)
    with open(blob_path, 'rb') as f:
        blob = f.read()

    vpk = Vpk(dota_dir)
    loc = parse_localization_dir(vpk)
    if not backup_matches(loc, manifest):
        say('Игра обновилась после установки - резервная копия устарела.')
        say('Скорее всего, обновление уже вернуло оригинальные файлы и патч снят.')
        say('Чтобы навести порядок: Steam -> Dota 2 -> Свойства -> Установленные файлы ->')
        say('«Проверить целостность файлов игры». После этого запустите install.bat заново.')
        shutil.rmtree(BACKUP_DIR, ignore_errors=True)
        return
    written = []
    touched = [vpk.dir_path]
    for info in manifest['sets'].values():
        path = vpk.archive_path(info['donor_entry'][2])
        if path not in touched:
            touched.append(path)
    times = collect_times(dota_dir, touched, manifest)
    for set_name, info in manifest['sets'].items():
        donor = info['donor_entry']
        data = blob[info['blob_off']:info['blob_off'] + info['blob_len']]
        vpk.write(donor[2], donor[3], data)
        ru = info['ru_entry']
        ru_now = loc.get(set_name, {}).get('russian')
        if ru_now is None:
            fail('в дереве нет русского набора %s' % set_name)
        vpk.set_entry_at(ru_now['rec'], ru[0], ru[1], ru[2], ru[3], ru[4])
        written.append((donor[2], donor[3], info['blob_len']))
        if not quiet:
            say('восстановлен %-24s' % set_name)
    # put the original chunk hashes and checksums back, then prove that the
    # archives really hold the original bytes
    vpk.data[28:28 + vpk.tree_size] = vpk.tree
    vpk.data[28 + vpk.tree_size:vpk.arc_end] = vpk.section
    # хеши мегабайтных чанков пересчитываем по самим архивам: файлы Valve
    # сейчас на месте, значит и хеши должны получиться исходными
    for folder, index, digest in manifest.get('chunks', []):
        try:
            fr = vpk.fraction_at(index)
        except struct.error:
            continue
        if fr['archive'] != folder:
            continue
        path = vpk.archive_path(folder)
        if not os.path.exists(path):
            continue
        vpk.section[index * FRACTION + 12:index * FRACTION + 28] = vpk.chunk_digest(fr, path)
    vpk.refresh_checksums()
    vpk.save()
    apply_times(dota_dir, times)
    # файл аддона откатываем только если он всё ещё наш: Steam переписывает
    # его при обновлении, и тогда возвращать надо его, а не Valve
    addon = manifest.get('addon')
    addon_backup = os.path.join(BACKUP_DIR, 'addon_russian.txt')
    if addon and os.path.exists(addon_backup):
        path = addon_file(dota_dir)
        current = sha256_file(path) if os.path.exists(path) else None
        if current == addon.get('patched_sha256'):
            with open(addon_backup, 'rb') as f:
                original = f.read()
            addon_times = collect_times(dota_dir, [path], manifest)
            with open(path, 'wb') as f:
                f.write(original)
            apply_times(dota_dir, addon_times)
            if not quiet:
                say('восстановлен addon_russian.txt')
        elif not quiet:
            say('addon_russian.txt обновлён игрой - не трогаю')
    shutil.rmtree(BACKUP_DIR, ignore_errors=True)
    if not quiet:
        vpk = Vpk(dota_dir)
        say()
        ok = vpk.check_checksums()
        bad = 0
        for folder, index, digest in manifest.get('chunks', []):
            try:
                fr = vpk.fraction_at(index)
            except struct.error:
                continue
            path = vpk.archive_path(folder)
            if fr['archive'] != folder or not os.path.exists(path):
                continue
            if vpk.chunk_digest(fr, path).hex() != digest:
                bad += 1
        say('Контрольные суммы архива: %s' % ('OK' if ok else 'НЕ СОШЛИСЬ'))
        if bad:
            say('ВНИМАНИЕ: %d фрагментов архива не совпадают с оригиналом - игра' % bad)
            say('обновилась после установки. Верните файлы через Steam: Свойства игры ->')
            say('Установленные файлы -> «Проверить целостность файлов игры».')
        else:
            say('Исходные файлы возвращены и проверены.')


def steam_dir_of(dota_dir):
    """Папка steamapps, где лежат манифесты установленных игр."""
    # .../steamapps/common/<игра>/game/dota -> .../steamapps
    for _ in range(4):
        dota_dir = os.path.dirname(dota_dir)
    return dota_dir


def current_build_id(dota_dir):
    """buildid текущей сборки игры из манифеста Steam.

    Игра обновляется, когда Steam меняет сборку; номер нужен, чтобы понять,
    что перевод пора накладывать заново.
    """
    path = os.path.join(steam_dir_of(dota_dir), 'appmanifest_570.acf')

    try:
        with open(path, encoding='utf-8', errors='replace') as f:
            text = f.read()
    except OSError:
        return None
    m = re.search(r'"buildid"\s+"(\d+)"', text)
    return m.group(1) if m else None


# ------------------------------------------------- автовосстановление

def steam_is_downloading(dota_dir):
    """Steam сейчас качает обновление - файлы игры в промежуточном состоянии.

    Пока идёт загрузка, файлы читаются и пишутся одновременно, и наложение
    перевода может записать свой файл поверх ещё не дописанного.
    """
    steam_dir = steam_dir_of(dota_dir)
    return os.path.isdir(os.path.join(steam_dir, 'downloading', '570'))


def addon_files_intact(dota_dir):
    """На месте ли наши версии файлов аддона.

    Эти файлы Valve отдаёт обычными файлами на диске, и Steam переписывает их
    при каждом обновлении - их надо возвращать.
    """
    manifest = read_manifest()
    for key, path in (('addon', addon_file(dota_dir)),
                      ('panorama', addon_panorama_file(dota_dir))):
        info = manifest.get(key)
        if not info or not info.get('patched_sha256'):
            continue
        if not os.path.exists(path):
            return False
        if sha256_file(path) != info['patched_sha256']:
            return False
    return True


def patch_is_intact(dota_dir):
    """На месте ли наш перевод в архивах.

    Steam при обновлении возвращает дерево к своему виду, и перевод пропадает
    из игры, хотя номер сборки может остаться прежним. Поэтому проверяем не
    только сборку, но и сами записи дерева: русский набор должен указывать на
    наш слот.
    """
    manifest = read_manifest()
    sets = manifest.get('sets')
    if not sets:
        return False
    try:
        vpk = Vpk(dota_dir)
        loc = parse_localization_dir(vpk)
    except (OSError, ValueError):
        return False
    for set_name, info in sets.items():
        now = loc.get(set_name, {}).get('russian')
        donor = info['donor_entry']
        if not now or (now['folder'], now['off']) != (donor[2], donor[3]):
            return False
    return True


def auto_restore(dota_dir):
    """Вернуть перевод, если игра обновилась или Steam переписал файлы.

    Возвращает True, если перевод пришлось накладывать заново.
    """
    manifest = read_manifest()
    if not manifest.get('sets'):
        say('Перевод не установлен - нечего восстанавливать.')
        return False
    build = current_build_id(dota_dir)
    if manifest.get('buildid') == build and addon_files_intact(dota_dir) \
            and patch_is_intact(dota_dir):
        return False
    if game_is_running():
        say('Игра запущена - вернусь к переводу после её закрытия.')
        return False
    if steam_is_downloading(dota_dir):
        say('Steam качает обновление - вернусь к переводу после загрузки.')
        return False
    say('Перевод слетел (сборка %s) - накладываю его заново.' % build)
    install(dota_dir, check_only=False)
    return True


def engine_python():
    """python рядом с этим скриптом - и в пакете, и в исходниках.

    Берём pythonw.exe: он работает без окна консоли, и фоновая задача не
    мигает чёрным окном у игрока.
    """
    for name in ('pythonw.exe', 'python.exe'):
        candidates = [
            os.path.join(os.path.dirname(APP_DIR), 'python', name),
            os.path.join(os.path.dirname(APP_DIR), '_build', 'dota2-ru-midway',
                         'python', name),
        ]
        for path in candidates:
            if os.path.isfile(path):
                return path
    return None


def install_engine(dota_dir):
    """Скопировать движок в %LOCALAPPDATA%.

    Нужен, чтобы автовосстановление работало, даже если пользователь удалит
    распакованный пакет: задача ссылается на копию, а не на исходник.
    """
    python_exe = engine_python()
    if not python_exe:
        say('Не найден встроенный python - автовосстановление не настроено.')
        return None
    src_python = os.path.dirname(python_exe)
    os.makedirs(os.path.join(ENGINE_DIR, 'app'), exist_ok=True)
    for name in ('install_ru.py', 'translations.json', 'english.json'):
        src = os.path.join(APP_DIR, name)
        if os.path.isfile(src):
            shutil.copy2(src, os.path.join(ENGINE_DIR, 'app', name))
    dst_python = os.path.join(ENGINE_DIR, 'python')
    if not os.path.isdir(dst_python):
        shutil.copytree(src_python, dst_python)
    return os.path.join(dst_python, os.path.basename(python_exe))


def write_restore_script(python_exe, dota_dir):
    """cmd-скрипт для ручного запуска проверки."""
    path = os.path.join(ENGINE_DIR, 'restore.cmd')
    with open(path, 'w', encoding='ascii', errors='replace') as f:
        f.write('@echo off\r\n'
                '"%s" "%s" --auto --quiet --path "%s"\r\n'
                % (python_exe, os.path.join(ENGINE_DIR, 'app', 'install_ru.py'), dota_dir))
    return path


def install_task(dota_dir):
    """Задатьча Windows: сама возвращает перевод после обновлений игры.

    Запускается pythonw.exe напрямую, без окна консоли: игрок не должен
    видеть мигающих окон.
    """
    python_exe = install_engine(dota_dir)
    if not python_exe:
        return False
    write_restore_script(python_exe, dota_dir)
    action = '"%s" "%s" --auto --quiet --path "%s"' % (
        python_exe, os.path.join(ENGINE_DIR, 'app', 'install_ru.py'), dota_dir)
    ok = True
    for name, extra in ((TASK_NAME, ['/SC', 'MINUTE', '/MO', '2']),
                        (TASK_NAME + ' (вход)', ['/SC', 'ONLOGON'])):
        args = ['schtasks', '/Create', '/TN', name, '/TR', action, '/F'] + extra
        try:
            out = subprocess.run(args, capture_output=True, text=True, timeout=60)
        except Exception as exc:
            say('не удалось создать задачу %s: %s' % (name, exc))
            ok = False
            continue
        if out.returncode != 0:
            say('не удалось создать задачу %s: %s'
                % (name, (out.stderr or out.stdout).strip()))
            ok = False
        else:
            say('задача создана: %s' % name)
    return ok


def remove_task():
    ok = True
    for name in (TASK_NAME, TASK_NAME + ' (вход)'):
        try:
            out = subprocess.run(['schtasks', '/Delete', '/TN', name, '/F'],
                                 capture_output=True, text=True, timeout=60)
        except Exception as exc:
            say('не удалось удалить задачу %s: %s' % (name, exc))
            ok = False
            continue
        if out.returncode != 0:
            say('задачи %s нет' % name)
        else:
            say('задача удалена: %s' % name)
    return ok


def collect_times(dota_dir, paths, manifest):
    """Базовое время файлов - то, которое Steam записал при установке.

    Steam при запуске игры сверяет время файлов со своим и перекачивает
    изменившиеся. Если после правки вернуть прежнее время, Steam не заметит
    изменения и не вернёт файл Valve поверх нашего.

    Если файл перекачивали (время отличается от нашего базового), значит
    время новое - берём его за базу.
    """
    stored = (manifest or {}).get('times') or {}
    out = {}
    for path in paths:
        key = os.path.relpath(path, os.path.dirname(dota_dir))
        try:
            now = os.path.getmtime(path)
        except OSError:
            continue
        base = stored.get(key)
        if base is None or abs(base - now) > 1:
            base = now
        out[key] = base
    return out


def apply_times(dota_dir, times):
    for key, stamp in times.items():
        try:
            os.utime(os.path.join(os.path.dirname(dota_dir), key), (stamp, stamp))
        except OSError:
            pass


def main():
    if sys.stdout is not None:
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    args = sys.argv[1:]
    global QUIET
    QUIET = '--quiet' in args
    say('Русская локализация ивента Dota 2 «Балаган безумия»')
    say('-' * 52)

    dota_dir = None
    if '--path' in args:
        idx = args.index('--path')
        if idx + 1 >= len(args):
            fail('после --path нужно указать папку игры')
        dota_dir = normalize_path(args[idx + 1])
        if not dota_dir:
            fail('по указанному пути игра не найдена')
    else:
        for a in args:
            if not a.startswith('--'):
                dota_dir = normalize_path(a)
                if dota_dir:
                    break
        if not dota_dir:
            dota_dir = find_game()
    if not dota_dir:
        say('Не удалось найти папку Dota 2 автоматически.')
        say('Перетащите папку игры на файл install.bat или запустите:')
        say('  install.bat --path "C:\\путь\\к\\dota 2 beta"')
        write_log()
        sys.exit(1)

    if '--uninstall' in args:
        remove_task()
        uninstall(dota_dir)
        write_log()
        return
    if '--untask' in args:
        remove_task()
        write_log()
        return
    if '--auto' in args:
        try:
            auto_restore(dota_dir)
        except PermissionError:
            fail('нет доступа к файлам игры - закройте Dota 2 и Steam, затем повторите')
        write_log()
        return
    if '--check' not in args and game_is_running():
        say('Игра сейчас запущена. Закройте Dota 2 и запустите установку ещё раз.')
        write_log()
        sys.exit(1)

    try:
        install(dota_dir, check_only='--check' in args)
        if '--task' in args:
            say()
            install_task(dota_dir)
    except PermissionError:
        fail('нет доступа к файлам игры - закройте Dota 2 и Steam, затем повторите')
    write_log()


if __name__ == '__main__':
    main()
