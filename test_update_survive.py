"""Тест: переживает ли патч обновление Steam.

Собирает песочницу (копия pak01_dir.vpk и изменённых архивов + копия
резервной копии установщика), имитирует обновление Steam (новое дерево с
оригинальными записями и хешами, архивы остаются с нашим переводом) и
запускает установщик. Оригинальная игра не затрагивается.

    python test_update_survive.py
"""

import hashlib
import importlib.util
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import zlib

sys.stdout.reconfigure(encoding='utf-8', errors='replace')
TOOLS = os.path.dirname(os.path.abspath(__file__))
REPO = TOOLS
# игра лежит рядом с папкой, в которой стоит этот скрипт:
# <корень игры>/localization_tools/repo/... -> <корень игры>/game/dota
GAME = os.environ.get('DOTA2_GAME_DIR') or os.path.join(
    os.path.dirname(os.path.dirname(TOOLS)), 'game', 'dota')
SANDBOX = os.path.join(TOOLS, 'sandbox_update_test')
REAL_STATE = os.path.join(os.environ.get('LOCALAPPDATA', TOOLS), 'Dota2RuMidway')

spec = importlib.util.spec_from_file_location('inst', os.path.join(REPO, 'app', 'install_ru.py'))
inst = importlib.util.module_from_spec(spec)
spec.loader.exec_module(inst)

PATCHED_ARCHIVES = [725, 701, 387, 720, 719, 671]


def step(text):
    print()
    print('### ' + text)


def needed_archives():
    """Архивы, к которым установщик обращается: доноры, слоты Valve, английские файлы."""
    out = set(PATCHED_ARCHIVES)
    with open(os.path.join(REAL_STATE, 'backup', 'manifest.json'), encoding='utf-8') as f:
        manifest = json.load(f)
    for info in manifest['sets'].values():
        out.add(info['ru_entry'][2])
        out.add(info['donor_entry'][2])
    vpk = inst.Vpk(GAME)
    loc = inst.parse_localization_dir(vpk)
    for set_name, langs in loc.items():
        # проверка целостности читает русские наборы всех наборов
        entry = langs.get('russian')
        if entry:
            out.add(entry['folder'])
        if set_name in inst.SETS:
            entry = langs.get('english')
            if entry:
                out.add(entry['folder'])
    return sorted(out)


def build_sandbox():
    if os.path.isdir(SANDBOX):
        shutil.rmtree(SANDBOX)
    dota = os.path.join(SANDBOX, 'game', 'dota')
    os.makedirs(dota)
    archives = needed_archives()
    for name in ['pak01_dir.vpk'] + ['pak01_%03d.vpk' % a for a in archives]:
        shutil.copy2(os.path.join(GAME, name), os.path.join(dota, name))
    print('скопировано архивов: %d' % len(archives))
    # папка аддона (иначе установщик не найдёт addon_russian.txt)
    addon = os.path.join(SANDBOX, 'game', 'dota_addons', 'dark_carnival', 'resource')
    os.makedirs(addon, exist_ok=True)
    src_addon = os.path.join(os.path.dirname(GAME), 'dota_addons', 'dark_carnival',
                             'resource', 'addon_russian.txt')
    dst_addon = os.path.join(addon, 'addon_russian.txt')
    orig_addon = os.path.join(REAL_STATE, 'backup', 'addon_russian.txt')
    if os.path.isfile(orig_addon):
        shutil.copy2(orig_addon, dst_addon)
    elif os.path.isfile(src_addon):
        shutil.copy2(src_addon, dst_addon)
    # английский файл аддона нужен установщику, чтобы понимать, какие строки
    # Valve перенесла из наборов в аддон
    src_en = os.path.join(os.path.dirname(GAME), 'dota_addons', 'dark_carnival',
                          'resource', 'addon_english.txt')
    if os.path.isfile(src_en):
        shutil.copy2(src_en, os.path.join(addon, 'addon_english.txt'))
    # своя копия состояния установщика (резервная копия, лог)
    state = os.path.join(SANDBOX, 'localappdata')
    os.makedirs(state, exist_ok=True)
    if os.path.isdir(os.path.join(REAL_STATE, 'backup')):
        shutil.copytree(os.path.join(REAL_STATE, 'backup'),
                        os.path.join(state, 'Dota2RuMidway', 'backup'))
    print('песочница: %s' % SANDBOX)


def simulate_update():
    """Steam заменил pak01_dir.vpk новым деревом, архивы остались нашими."""
    path = os.path.join(SANDBOX, 'game', 'dota', 'pak01_dir.vpk')
    with open(path, 'rb') as f:
        data = bytearray(f.read())
    sig, ver, tree_size, file_data, arc_md5, other_md5, sig_size = struct.unpack_from('<7I', data, 0)
    tree = bytearray(data[28:28 + tree_size])
    section = bytearray(data[28 + tree_size:28 + tree_size + arc_md5])
    arc_end = 28 + tree_size + arc_md5

    with open(os.path.join(REAL_STATE, 'backup', 'manifest.json'), encoding='utf-8') as f:
        manifest = json.load(f)

    for set_name, info in manifest['sets'].items():
        key = ('%s_russian' % set_name).encode()
        idx = tree.find(key + b'\x00')
        if idx < 0:
            continue
        crc, pad, folder, off, size = info['ru_entry']
        struct.pack_into('<IHHII', tree, idx + len(key) + 1, crc, pad, folder, off, size)
    for _folder, index, digest in manifest.get('chunks', []):
        section[index * 28 + 12:index * 28 + 28] = bytes.fromhex(digest)
    data[28:28 + tree_size] = tree
    data[28 + tree_size:arc_end] = section
    # Steam пересчитывает контрольные суммы своего нового файла, а не
    # переносит старые - иначе получился бы битый пакет
    data[arc_end:arc_end + 16] = hashlib.md5(bytes(tree)).digest()
    data[arc_end + 16:arc_end + 32] = hashlib.md5(bytes(section)).digest()
    data[arc_end + 32:arc_end + 48] = hashlib.md5(bytes(data[:arc_end + 32])).digest()
    with open(path, 'wb') as f:
        f.write(data)
    print('имитация обновления: дерево и хеши - как у Valve, архивы - с нашим переводом')


def simulate_archives_restored():
    """Steam перекачал архивы, которые мы правили: в них снова файлы Valve,
    а pak01_dir.vpk остался наш (дерево указывает на наш слот, наши хеши)."""
    with open(os.path.join(REAL_STATE, 'backup', 'manifest.json'), encoding='utf-8') as f:
        manifest = json.load(f)
    with open(os.path.join(REAL_STATE, 'backup', 'ranges.bin'), 'rb') as f:
        blob = f.read()
    dota = os.path.join(SANDBOX, 'game', 'dota')
    for set_name, info in manifest['sets'].items():
        donor = info['donor_entry']
        original = blob[info['blob_off']:info['blob_off'] + info['blob_len']]
        with open(os.path.join(dota, 'pak01_%03d.vpk' % donor[2]), 'r+b') as f:
            f.seek(donor[3])
            f.write(original)
    print('имитация обновления: архивы перекачаны Valve, pak01_dir.vpk остался наш')


def run_installer(extra=()):
    env = dict(os.environ)
    env['LOCALAPPDATA'] = os.path.join(SANDBOX, 'localappdata')
    # песочница - копия архивов, запущенная у пользователя игра её не трогает
    env['DOTA2_RU_IGNORE_RUNNING'] = '1'
    cmd = [sys.executable, os.path.join(REPO, 'app', 'install_ru.py'),
           '--path', os.path.join(SANDBOX, 'game', 'dota')] + list(extra)
    proc = subprocess.run(cmd, env=env, capture_output=True, text=True,
                          encoding='utf-8', errors='replace')
    print(proc.stdout)
    if proc.stderr.strip():
        print('stderr:', proc.stderr.strip())
    return proc


def check_archives():
    """Хеши мегабайтных чанков - то, что проверяет клиент."""
    path = os.path.join(SANDBOX, 'game', 'dota', 'pak01_dir.vpk')
    with open(path, 'rb') as f:
        data = f.read()
    sig, ver, tree_size, file_data, arc_md5, other_md5, sig_size = struct.unpack_from('<7I', data, 0)
    arc_end = 28 + tree_size + arc_md5
    ok_tree = data[arc_end:arc_end + 16] == hashlib.md5(data[28:28 + tree_size]).digest()
    ok_sec = data[arc_end + 16:arc_end + 32] == hashlib.md5(data[28 + tree_size:arc_end]).digest()
    ok_whole = data[arc_end + 32:arc_end + 48] == hashlib.md5(data[:arc_end + 32]).digest()
    print('md5(tree)=%s md5(секция)=%s md5(файл)=%s' % (
        'OK' if ok_tree else 'BAD', 'OK' if ok_sec else 'BAD', 'OK' if ok_whole else 'BAD'))
    section = data[28 + tree_size:arc_end]
    bad = []
    for archive in PATCHED_ARCHIVES:
        apath = os.path.join(SANDBOX, 'game', 'dota', 'pak01_%03d.vpk' % archive)
        size = os.path.getsize(apath)
        with open(apath, 'rb') as f:
            for i in range(arc_md5 // 28):
                a, h, off, ln = struct.unpack_from('<HHII', section, i * 28)
                if a != archive or off + ln > size:
                    continue
                f.seek(off)
                blob = f.read(ln)
                digest = (hashlib.md5(blob).digest() if h == 0 else
                          __import__('blake3').blake3(blob).digest())[:16]
                if digest != section[i * 28 + 12:i * 28 + 28]:
                    bad.append((archive, off))
    print('испорченных чанков в изменённых архивах: %d' % len(bad))
    return not bad and ok_tree and ok_sec and ok_whole


def check_translations():
    with open(os.path.join(REPO, 'app', 'translations.json'), encoding='utf-8') as f:
        payload = json.load(f)
    dota = os.path.join(SANDBOX, 'game', 'dota')
    vpk = inst.Vpk(dota)
    loc = inst.parse_localization_dir(vpk)
    ok = bad = missing = 0
    for set_name, wanted in payload.items():
        entry = loc.get(set_name, {}).get('russian')
        if entry is None:
            print('%-24s нет набора' % set_name)
            continue
        values = inst.token_map(
            vpk.read(entry['folder'], entry['off'], entry['size']).decode('utf-8-sig', 'replace'))
        for key, value in wanted.items():
            if key not in values:
                missing += 1
            elif values[key] == value:
                ok += 1
            else:
                bad += 1
    print('переводов: совпали %d, не совпали %d, нет %d' % (ok, bad, missing))
    return ok, bad, missing


def check_addon():
    """Наши переводы в файле аддона (его Valve переписала 10 декабря)."""
    payload = json.load(open(os.path.join(REPO, 'app', 'translations.json'),
                            encoding='utf-8'))
    path = os.path.join(SANDBOX, 'game', 'dota_addons', 'dark_carnival', 'resource',
                        'addon_russian.txt')
    if not os.path.isfile(path):
        return 0
    with open(path, encoding='utf-8-sig', errors='replace') as f:
        values = inst.token_map(f.read())
    ok = 0
    for wanted in payload.values():
        for key, value in wanted.items():
            if values.get(key) == value:
                ok += 1
    return ok


def check_uninstall():
    """Откат должен вернуть байты Valve и исходные записи дерева."""
    with open(os.path.join(REAL_STATE, 'backup', 'manifest.json'), encoding='utf-8') as f:
        manifest = json.load(f)
    with open(os.path.join(REAL_STATE, 'backup', 'ranges.bin'), 'rb') as f:
        blob = f.read()
    dota = os.path.join(SANDBOX, 'game', 'dota')
    vpk = inst.Vpk(dota)
    loc = inst.parse_localization_dir(vpk)
    problems = []
    for set_name, info in manifest['sets'].items():
        donor = info['donor_entry']
        original = blob[info['blob_off']:info['blob_off'] + info['blob_len']]
        with open(os.path.join(dota, 'pak01_%03d.vpk' % donor[2]), 'rb') as f:
            f.seek(donor[3])
            current = f.read(len(original))
        if current != original:
            problems.append('%s: в слоте не оригинал Valve' % set_name)
        ru = loc.get(set_name, {}).get('russian')
        ru_old = info['ru_entry']
        if ru is None:
            problems.append('%s: нет русского набора' % set_name)
        elif (ru['folder'], ru['off'], ru['size']) != (ru_old[2], ru_old[3], ru_old[4]):
            problems.append('%s: запись дерева не возвращена' % set_name)
    print('проблем с откатом: %d' % len(problems))
    for line in problems[:10]:
        print('  ' + line)
    return not problems


def main():
    failures = []
    scenarios = (('архивы остались с переводом, дерево новое', simulate_update, ()),
                 ('архивы перекачаны Valve, дерево старое', simulate_archives_restored, ()),
                 ('автовосстановление после обновления', simulate_update, ('--auto',)))
    for scenario, simulate, extra in scenarios:
        print()
        print('=' * 70)
        print('СЦЕНАРИЙ: %s' % scenario)
        print('=' * 70)
        step('1. Собираю песочницу')
        build_sandbox()

        step('2. Имитирую обновление Steam')
        simulate()

        step('3. Запускаю установщик (как install.bat у пользователя)')
        proc = run_installer(extra)

        step('4. Проверяю целостность архивов')
        integrity = check_archives()

        step('5. Проверяю, что перевод на месте')
        ok, bad, missing = check_translations()
        addon_ok = check_addon()
        print('переводов в файле аддона: %d' % addon_ok)

        print()
        print('ИТОГ сценария: целостность %s, переводов на месте %d, в аддоне %d'
              % ('OK' if integrity else 'СБОЙ', ok, addon_ok))
        if not integrity or ok < 1000 or addon_ok < 700:
            failures.append(scenario)
            print('СЦЕНАРИЙ НЕ ПРОЙДЕН')
        else:
            print('СЦЕНАРИЙ ПРОЙДЕН')

    print()
    print('=' * 70)
    print('СЦЕНАРИЙ: откат (uninstall) после установки')
    print('=' * 70)
    step('1. Собираю песочницу и ставлю перевод')
    build_sandbox()
    run_installer()

    step('2. Откатываю')
    run_installer(('--uninstall',))

    step('3. Проверяю, что файлы Valve вернулись')
    uninstalled = check_uninstall()
    if not uninstalled:
        failures.append('откат не вернул оригиналы')
        print('СЦЕНАРИЙ НЕ ПРОЙДЕН')
    else:
        print('СЦЕНАРИЙ ПРОЙДЕН')

    print()
    if failures:
        print('НЕ ПРОЙДЕНЫ СЦЕНАРИИ: %s' % '; '.join(failures))
        sys.exit(1)
    print('ВСЕ СЦЕНАРИИ ПРОЙДЕНЫ')


if __name__ == '__main__':
    main()
