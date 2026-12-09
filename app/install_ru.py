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

# Каталог с нашими файлами локализации. Он лежит рядом с папками игры, но
# Steam о нём не знает, поэтому обновления его не трогают. Чтобы клиент взял
# файлы оттуда, а не из pak01.vpk, каталог добавляется первым в список путей
# поиска в gameinfo.gi (у каждого языкового слоя игры свой gameinfo.gi).
OVERRIDE_DIR_NAME = 'dota_ru'
GAMEINFO_FILES = ('dota', 'dota_russian', 'dota_koreana', 'dota_schinese', 'dota_lv')

FRACTION = 28          # размер записи в секции хешей чанков
MD5, BLAKE3 = 0, 1
TOKEN_RE = re.compile(
    r'^(?P<indent>[ \t]*)"(?P<key>(?:[^"\\]|\\.)*)"(?P<gap>[ \t]+)'
    r'"(?P<value>(?:[^"\\]|\\.)*)"(?P<tail>.*)$')

LOG = []


def say(text=''):
    print(text)
    LOG.append(text)


def fail(text):
    say()
    say('ОШИБКА: ' + text)
    write_log()
    sys.exit(1)


def write_log():
    try:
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

def game_root(dota_dir):
    """Корень игры - папка, где лежат dota/, core/ и dota_addons/."""
    return os.path.dirname(dota_dir)


def override_dir(dota_dir):
    return os.path.join(game_root(dota_dir), OVERRIDE_DIR_NAME)


def gameinfo_path(dota_dir, layer):
    return os.path.join(game_root(dota_dir), layer, 'gameinfo.gi')


def write_override_files(dota_dir, files):
    """Разложить файлы локализации в наш каталог (Steam его не трогает)."""
    base = override_dir(dota_dir)
    for rel, data in files.items():
        path = os.path.join(base, rel.replace('/', os.sep))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'wb') as f:
            f.write(data)
    return base


def patch_gameinfo(dota_dir):
    """Поставить наш каталог первым путём поиска во всех gameinfo.gi игры.

    У каждого языкового слоя (dota, dota_russian, ...) свой gameinfo.gi, и
    клиент берёт тот, что соответствует текущему языку. Поэтому правим все.
    """
    changed = []
    for layer in GAMEINFO_FILES:
        path = gameinfo_path(dota_dir, layer)
        if not os.path.isfile(path):
            continue
        with open(path, encoding='utf-8', errors='replace', newline='') as f:
            text = f.read()
        # путь должен совпасть целиком: 'dota_ru' встречается и в 'dota_russian'
        if re.search(r'(?m)^[ \t]*Game[ \t]+%s[ \t]*$' % re.escape(OVERRIDE_DIR_NAME), text):
            continue
        bak = os.path.join(BACKUP_DIR, 'gameinfo', layer + '.gameinfo.gi')
        os.makedirs(os.path.dirname(bak), exist_ok=True)
        if not os.path.exists(bak):
            shutil.copy2(path, bak)
        i = text.find('SearchPaths')
        if i < 0:
            continue
        j = text.find('{', i)
        if j < 0:
            continue
        if '\r\n' in text:
            entry = '\r\n\t\t\tGame\t\t\t\t%s\r\n' % OVERRIDE_DIR_NAME
        else:
            entry = '\n\t\t\tGame\t\t\t\t%s\n' % OVERRIDE_DIR_NAME
        text = text[:j + 1] + entry + text[j + 1:]
        with open(path, 'w', encoding='utf-8', errors='replace', newline='') as f:
            f.write(text)
        changed.append(layer)
    return changed


def restore_gameinfo(dota_dir):
    """Вернуть исходные gameinfo.gi."""
    bak_dir = os.path.join(BACKUP_DIR, 'gameinfo')
    if not os.path.isdir(bak_dir):
        return 0
    restored = 0
    for name in os.listdir(bak_dir):
        layer = name[:-len('.gameinfo.gi')] if name.endswith('.gameinfo.gi') else name
        path = gameinfo_path(dota_dir, layer)
        if os.path.exists(path):
            shutil.copy2(os.path.join(bak_dir, name), path)
            restored += 1
    shutil.rmtree(bak_dir, ignore_errors=True)
    return restored


def install_path_method(dota_dir):
    """Положить переводы в отдельный каталог и подключить его через gameinfo.gi.

    Архивы игры при этом не трогаются, поэтому обновления Steam не могут
    сломать установку.
    """
    vpk = Vpk(dota_dir)
    loc = parse_localization_dir(vpk)
    translations, english = load_payload()
    items = plan(vpk, loc, translations, english)
    files = {}
    for it in items:
        if it.get('error'):
            say('  пропущен %-24s %s' % (it['set'], it['error']))
            continue
        files['resource/localization/%s_russian.txt' % it['set']] = it['data']
    base = write_override_files(dota_dir, files)
    changed = patch_gameinfo(dota_dir)
    say('файлов записано в %s: %d' % (base, len(files)))
    say('gameinfo.gi обновлён: %s' % (', '.join(changed) if changed else 'ничего'))


def load_payload():
    with open(os.path.join(APP_DIR, 'translations.json'), encoding='utf-8') as f:
        translations = json.load(f)
    with open(os.path.join(APP_DIR, 'english.json'), encoding='utf-8') as f:
        english = json.load(f)
    return translations, english


def plan(vpk, loc, translations, english):
    """Что именно будет записано. Возвращает список решений по наборам."""
    plan_items = []
    for set_name in SETS:
        item = {'set': set_name, 'apply': {}, 'stale': [], 'valve': [], 'missing': [],
                'donor': None, 'data': None, 'ru_entry': None, 'donor_entry': None}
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
        # a russian entry that shares its slot with another locale has already
        # been redirected by an earlier install
        shared = [lang for lang, e in loc[set_name].items()
                  if lang != 'russian' and e['folder'] == ru_entry['folder']
                  and e['off'] == ru_entry['off']]
        if shared:
            item['error'] = REDIRECTED
            plan_items.append(item)
            continue
        ru_text = vpk.read(ru_entry['folder'], ru_entry['off'], ru_entry['size']).decode('utf-8-sig', 'replace')
        en_text = vpk.read(en_entry['folder'], en_entry['off'], en_entry['size']).decode('utf-8-sig', 'replace')
        en_now = token_map(en_text)
        ru_now = token_map(ru_text)
        snapshot = english.get(set_name, {})
        for key, value in translations.get(set_name, {}).items():
            if key not in en_now:
                item['missing'].append(key)
                continue
            if key in snapshot and snapshot[key] != en_now[key]:
                item['stale'].append(key)
                continue
            current = ru_now.get(key)
            if current is not None and current != en_now[key]:
                item['valve'].append(key)
                continue
            item['apply'][key] = value
        merged = merge_file(ru_text, item['apply'])
        data = merged.encode('utf-8')
        if not data.startswith(b'\xef\xbb\xbf'):
            data = b'\xef\xbb\xbf' + data
        item['data'] = data
        item['ru_entry'] = ru_entry
        # донор: слот другого языка, минимальный из подходящих по размеру
        donors = [(lang, e) for lang, e in loc[set_name].items()
                  if lang not in ('russian', 'english') and e['size'] >= len(data)]
        donors.sort(key=lambda t: t[1]['size'])
        if donors:
            item['donor'], item['donor_entry'] = donors[0]
        else:
            item['error'] = 'нет слота нужного размера (%d байт)' % len(data)
        plan_items.append(item)
    return plan_items


def backup_matches(loc, manifest):
    """True when the backup belongs to the build that is installed right now.

    After a game update the archives are replaced, so the donor slots recorded
    in the manifest no longer exist - such a backup cannot be used.
    """
    sets = manifest.get('sets', {})
    if not sets:
        return False
    for set_name, info in sets.items():
        donor = info['donor_entry']
        now = loc.get(set_name, {}).get(info['donor_lang'])
        if now is None or now['folder'] != donor[2] or now['off'] != donor[3] \
                or now['size'] != donor[4]:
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


def install(dota_dir, check_only=False):
    vpk = Vpk(dota_dir)
    loc = parse_localization_dir(vpk)
    translations, english = load_payload()
    items = plan(vpk, loc, translations, english)

    say('Игра: %s' % dota_dir)
    say('Наборов локализации в архиве: %d' % len(loc))
    say()
    say('%-24s %9s %9s %9s %9s' % ('набор', 'переводов', 'устарело', 'есть у Valve', 'нет ключа'))
    total_apply = 0
    for it in items:
        if it.get('error'):
            say('%-24s %s' % (it['set'], it['error']))
            continue
        say('%-24s %9d %9d %9d %9d' % (it['set'], len(it['apply']), len(it['stale']),
                                        len(it['valve']), len(it['missing'])))
        total_apply += len(it['apply'])
    say()
    say('Будет применено переводов: %d' % total_apply)

    if check_only:
        say('Режим проверки - файлы не изменялись.')
        return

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

    redirected = [it['set'] for it in items if it.get('error') == REDIRECTED]
    if redirected:
        manifest_path = os.path.join(BACKUP_DIR, 'manifest.json')
        covered = set()
        if os.path.isfile(manifest_path):
            with open(manifest_path, encoding='utf-8') as f:
                covered = set(json.load(f).get('sets', {}))
        lost = [s for s in redirected if s not in covered]
        if lost:
            say()
            say('ВНИМАНИЕ: наборы %s уже перенаправлены, но резервной копии для них'
                % ', '.join(lost))
            say('нет - uninstall.bat их не вернёт. Полный откат возможен только через')
            say('проверку целостности файлов в Steam.')

    if os.path.isdir(BACKUP_DIR):
        manifest_path = os.path.join(BACKUP_DIR, 'manifest.json')
        old_manifest = None
        if os.path.isfile(manifest_path):
            with open(manifest_path, encoding='utf-8') as f:
                old_manifest = json.load(f)
        if old_manifest and backup_matches(loc, old_manifest):
            say('Найдена предыдущая установка - сначала возвращаю исходные файлы.')
            uninstall(dota_dir, quiet=True)
        else:
            say('Найдена резервная копия от старой версии игры - она не подходит, удаляю.')
            shutil.rmtree(BACKUP_DIR, ignore_errors=True)

    vpk = Vpk(dota_dir)
    loc = parse_localization_dir(vpk)
    items = plan(vpk, loc, translations, english)

    manifest = {'version': 1, 'when': time.strftime('%Y-%m-%d %H:%M:%S'), 'sets': {}}
    ranges_blob = bytearray()
    written = []
    for it in items:
        if it.get('error'):
            say('пропущен %-24s %s' % (it['set'], it['error']))
            continue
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
    manifest['chunks'] = saved_chunks
    manifest['checksums'] = [
        bytes(vpk.data[vpk.arc_end + k * 16:vpk.arc_end + k * 16 + 16]).hex() for k in range(3)]
    for folder, ranges in changed.items():
        n = vpk.refresh_chunks(folder, ranges)
        say('архив %03d: пересчитано хешей чанков - %d' % (folder, n))
    vpk.refresh_checksums()
    vpk.save()

    os.makedirs(BACKUP_DIR, exist_ok=True)
    with open(os.path.join(BACKUP_DIR, 'manifest.json'), 'w', encoding='utf-8') as f:
        json.dump(manifest, f, ensure_ascii=False, indent=1)
    with open(os.path.join(BACKUP_DIR, 'ranges.bin'), 'wb') as f:
        f.write(ranges_blob)

    patch_addon_name(dota_dir)

    verify(dota_dir)


def addon_file(dota_dir):
    return os.path.join(dota_dir, '..', 'dota_addons', 'dark_carnival', 'resource',
                        'addon_russian.txt')


def patch_addon_name(dota_dir):
    """Add the russian name of the game mode to the addon's own file.

    The addon ships one file per language and the russian one is empty, so the
    mode shows up as "Dark Carnival" in the game mode list.
    """
    path = addon_file(dota_dir)
    if not os.path.exists(path):
        return
    with open(path, encoding='utf-8-sig') as f:
        text = f.read()
    if '"addon_game_name"' in text:
        return
    backup = os.path.join(BACKUP_DIR, 'addon_russian.txt')
    if not os.path.exists(backup):
        shutil.copy2(path, backup)
    lines = text.split('\r\n') if '\r\n' in text else text.split('\n')
    newline = '\r\n' if '\r\n' in text else '\n'
    for index, line in enumerate(lines):
        if line.strip() == '{':
            lines.insert(index + 1, '\t\t"addon_game_name"\t\t\t\t\t\t\t\t"Балаган безумия"')
            break
    with open(path, 'wb') as f:
        f.write(b'\xef\xbb\xbf' + newline.join(lines).encode('utf-8'))
    say('добавлено название режима в addon_russian.txt')


def verify(dota_dir):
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
    say()
    if not written_sets:
        say('Ничего не записано: русские наборы уже перенаправлены на прошлую')
        say('установку, а откатить её уже нечем (игра обновлялась). Что делать:')
        say('Steam -> Dota 2 -> Свойства -> Установленные файлы ->')
        say('«Проверить целостность файлов игры», затем запустите install.bat заново.')
        return
    say('Готово. Запустите Dota 2 - ивент будет на русском.')


def uninstall(dota_dir, quiet=False):
    # наш каталог и правка gameinfo.gi
    restored = restore_gameinfo(dota_dir)
    override = override_dir(dota_dir)
    if os.path.isdir(override):
        shutil.rmtree(override, ignore_errors=True)
    if not quiet:
        if restored:
            say('gameinfo.gi восстановлен: %d' % restored)
        if os.path.isdir(override):
            say('каталог %s удалён' % override)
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
    for _folder, index, digest in manifest.get('chunks', []):
        vpk.section[index * FRACTION + 12:index * FRACTION + 28] = bytes.fromhex(digest)
    vpk.data[28 + vpk.tree_size:vpk.arc_end] = vpk.section
    saved = manifest.get('checksums')
    if saved:
        for k, digest in enumerate(saved):
            vpk.data[vpk.arc_end + k * 16:vpk.arc_end + k * 16 + 16] = bytes.fromhex(digest)
    else:
        vpk.refresh_checksums()
    vpk.save()
    addon_backup = os.path.join(BACKUP_DIR, 'addon_russian.txt')
    if os.path.exists(addon_backup):
        shutil.copy2(addon_backup, addon_file(dota_dir))
    shutil.rmtree(BACKUP_DIR, ignore_errors=True)
    if not quiet:
        vpk = Vpk(dota_dir)
        say()
        ok = vpk.check_checksums()
        bad = 0
        for folder, index, digest in manifest.get('chunks', []):
            fr = None
            for item in vpk.fractions():
                if item['i'] == index:
                    fr = item
                    break
            if fr is None:
                continue
            with open(vpk.archive_path(folder), 'rb') as f:
                f.seek(fr['off'])
                chunk = f.read(fr['len'])
            got = (hashlib.md5(chunk).digest() if fr['type'] == MD5
                   else __import__('blake3').blake3(chunk).digest())[:16]
            if got.hex() != digest:
                bad += 1
        say('Контрольные суммы архива: %s' % ('OK' if ok else 'НЕ СОШЛИСЬ'))
        if bad:
            say('ВНИМАНИЕ: %d фрагментов архива не совпадают с оригиналом - игра' % bad)
            say('обновилась после установки. Верните файлы через Steam: Свойства игры ->')
            say('Установленные файлы -> «Проверить целостность файлов игры».')
        else:
            say('Исходные файлы возвращены и проверены.')


def main():
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    args = sys.argv[1:]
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
        uninstall(dota_dir)
        write_log()
        return
    if '--check' not in args and game_is_running():
        say('Игра сейчас запущена. Закройте Dota 2 и запустите установку ещё раз.')
        write_log()
        sys.exit(1)

    method = 'path'
    if '--method' in args:
        method = args[args.index('--method') + 1].lower()
    if method not in ('path', 'vpk', 'both'):
        fail('неизвестный метод: %s (доступны path, vpk, both)' % method)

    try:
        if method in ('path', 'both'):
            say('Метод: отдельный каталог + gameinfo.gi')
            install_path_method(dota_dir)
            say()
        if method in ('vpk', 'both'):
            say('Метод: правка архивов игры')
            install(dota_dir, check_only='--check' in args)
    except PermissionError:
        fail('нет доступа к файлам игры - закройте Dota 2 и Steam, затем повторите')
    write_log()


if __name__ == '__main__':
    main()
